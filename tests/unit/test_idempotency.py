"""Tests for the Idempotency-Key header of the upload endpoint."""

from __future__ import annotations

import asyncio
import threading
from io import BytesIO
from typing import TYPE_CHECKING, Any
from unittest.mock import MagicMock, patch

import fakeredis
import pytest
from fastapi import status
from fastapi.testclient import TestClient
from redis.exceptions import ConnectionError as RedisConnectionError

from rag_processor.api import idempotency, ingest
from rag_processor.api.idempotency import confirm_claim, run_once
from rag_processor.auth.dependencies import get_current_user
from rag_processor.auth.models import CloudflareUser
from rag_processor.core.config import Settings, settings
from rag_processor.main import app, create_app

if TYPE_CHECKING:
    from collections.abc import Callable, Generator
    from pathlib import Path

    from httpx import Response

INGEST = "rag_processor.api.ingest"
GET_REDIS = "rag_processor.api.idempotency.get_redis_client"


@pytest.fixture(autouse=True)
def ingest_settings(tmp_path: Path) -> Generator[Settings, None, None]:
    """Use the shipped settings with queueing on and a temp directory."""
    shipped = Settings(
        _env_file=None,  # pyright: ignore[reportCallIssue]
        upload_dir=str(tmp_path),
        enqueue_enabled=True,
    )
    with (
        patch("rag_processor.auth.cloudflare.settings") as auth,
        patch(f"{INGEST}.settings", shipped),
    ):
        auth.cloudflare_enabled = False
        yield shipped


@pytest.fixture(autouse=True)
def key_redis() -> Generator[fakeredis.FakeRedis, None, None]:
    """Keep the claims in an in-memory Redis."""
    fake = fakeredis.FakeRedis(decode_responses=True)
    with patch(GET_REDIS, return_value=fake):
        yield fake


@pytest.fixture(autouse=True)
def enqueue() -> Generator[MagicMock, None, None]:
    """Replace the queue."""
    with patch(f"{INGEST}.enqueue_batch_jobs") as mock:
        yield mock


@pytest.fixture
def client() -> Generator[TestClient, None, None]:
    """Create a client that turns unhandled server errors into 500 responses."""
    yield TestClient(app, raise_server_exceptions=False)
    app.dependency_overrides.clear()


def _upload(
    client: TestClient,
    key: str | None,
    content: bytes = b"hello\n",
    name: str = "a.txt",
    **data: Any,
) -> Response:
    return client.post(
        "/api/v1/ingest",
        files=[("files", (name, BytesIO(content), "text/plain"))],
        data=data,
        headers={} if key is None else {"Idempotency-Key": key},
    )


def _log_in(email: str, user_id: str | None = None) -> None:
    app.dependency_overrides[get_current_user] = lambda: CloudflareUser(
        email=email,
        user_id=user_id,
        groups=[],
        issued_at="2026-01-01T00:00:00Z",
        expires_at="2026-01-01T00:00:00Z",
    )


class TestRepeatedRequest:
    """A client that got no answer can send the same upload again."""

    def test_returns_the_original_response(
        self, client: TestClient, enqueue: MagicMock, tmp_path: Path
    ) -> None:
        """The files are stored and queued once."""
        first = _upload(client, "key-1")
        second = _upload(client, "key-1")

        assert first.status_code == second.status_code == status.HTTP_201_CREATED
        assert second.json() == first.json()
        enqueue.assert_called_once()
        assert len(list(tmp_path.iterdir())) == 1

    @pytest.mark.parametrize("keys", [("key-1", "key-2"), (None, None)])
    def test_other_requests_are_new_uploads(
        self, client: TestClient, keys: tuple[str | None, str | None]
    ) -> None:
        """Without the same key, equal files are two batches."""
        first, second = (_upload(client, key).json() for key in keys)

        assert first["batch_id"] != second["batch_id"]

    @pytest.mark.parametrize(
        "users",
        [
            (("a@example.com", "1"), ("b@example.com", "2")),
            (("a@example.com", None), ("b@example.com", None)),
        ],
        ids=["by-id", "by-email"],
    )
    def test_keys_belong_to_the_user(
        self, client: TestClient, users: tuple[tuple[str, str | None], ...]
    ) -> None:
        """Nobody gets a response meant for someone else."""
        responses: list[dict[str, Any]] = []
        for user in users:
            _log_in(*user)
            responses.append(_upload(client, "key-1").json())

        assert responses[0]["batch_id"] != responses[1]["batch_id"]

    @pytest.mark.parametrize(
        "changed",
        [
            {"content": b"another size\n"},
            {"name": "b.txt"},
            {"priority": "high"},
        ],
        ids=["size", "name", "priority"],
    )
    def test_same_key_for_another_upload_is_refused(
        self, client: TestClient, enqueue: MagicMock, changed: dict[str, Any]
    ) -> None:
        """Answering with the old response would silently lose the new files."""
        _upload(client, "key-1")
        response = _upload(client, "key-1", **changed)

        assert response.status_code == status.HTTP_422_UNPROCESSABLE_CONTENT
        assert "different upload" in response.json()["detail"]
        enqueue.assert_called_once()


class TestWhileRunning:
    """Two requests with one key at the same time."""

    def test_second_request_gets_409(
        self, client: TestClient, enqueue: MagicMock
    ) -> None:
        """The second one is told to wait instead of starting a second batch."""
        overlapping: list[Response] = []

        def send_again(*_: object) -> None:
            overlapping.append(_upload(client, "key-1"))

        enqueue.side_effect = send_again
        response = _upload(client, "key-1")

        assert response.status_code == status.HTTP_201_CREATED
        assert overlapping[0].status_code == status.HTTP_409_CONFLICT
        assert enqueue.call_count == 1

    def test_only_one_of_many_wins(
        self, client: TestClient, enqueue: MagicMock
    ) -> None:
        """The claim is atomic."""
        barrier = threading.Barrier(5)
        codes: list[int] = []

        def send() -> None:
            barrier.wait()
            codes.append(_upload(client, "key-1").status_code)

        threads = [threading.Thread(target=send) for _ in range(5)]
        for thread in threads:
            thread.start()
        for thread in threads:
            thread.join()

        assert set(codes) <= {status.HTTP_201_CREATED, status.HTTP_409_CONFLICT}
        enqueue.assert_called_once()


class TestFailure:
    """A failed upload can be sent again with the same key."""

    def test_queue_failure_releases_the_key(
        self, client: TestClient, enqueue: MagicMock
    ) -> None:
        """The retry is a normal first attempt."""
        enqueue.side_effect = [RedisConnectionError("down"), None]

        first = _upload(client, "key-1")
        assert first.status_code == status.HTTP_503_SERVICE_UNAVAILABLE
        assert _upload(client, "key-1").status_code == status.HTTP_201_CREATED

    def test_rejected_upload_releases_the_key(
        self, client: TestClient, key_redis: fakeredis.FakeRedis
    ) -> None:
        """Nothing was stored, so there is nothing to protect from a repeat."""
        response = _upload(client, "key-1", content=b"")

        assert response.status_code == status.HTTP_400_BAD_REQUEST
        assert key_redis.keys() == []

    @pytest.mark.asyncio
    async def test_cancelled_request_releases_the_key(
        self, key_redis: fakeredis.FakeRedis
    ) -> None:
        """A shutdown or disconnect in the middle counts as a failure."""
        started = asyncio.Event()

        async def never_finishes() -> str:
            started.set()
            await asyncio.Event().wait()
            return "unreachable"

        task = asyncio.create_task(run_once("user", "key", [], never_finishes))
        await asyncio.wait_for(started.wait(), timeout=5)
        assert len(key_redis.keys()) == 1

        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task
        assert key_redis.keys() == []

    def test_unreachable_redis_refuses_the_upload(
        self, client: TestClient, enqueue: MagicMock, tmp_path: Path
    ) -> None:
        """Going ahead without the promised protection is not an option."""
        with patch(GET_REDIS) as get_redis:
            get_redis.return_value.set.side_effect = RedisConnectionError("down")
            response = _upload(client, "key-1")

        assert response.status_code == status.HTTP_503_SERVICE_UNAVAILABLE
        assert "down" not in response.text
        # The web page shows this to the person who is uploading
        detail = response.json()["detail"]
        assert "Idempotency" not in detail
        assert "the upload was not started" in detail
        enqueue.assert_not_called()
        assert list(tmp_path.iterdir()) == []

    def test_response_that_cannot_be_stored_is_still_a_success(
        self, client: TestClient, enqueue: MagicMock, key_redis: fakeredis.FakeRedis
    ) -> None:
        """The batch is queued by then, so the client must not hear otherwise."""
        broken = patch.object(
            key_redis, "transaction", side_effect=RedisConnectionError("down")
        )
        # Redis goes away once the batch is queued
        enqueue.side_effect = lambda *_: broken.start()
        response = _upload(client, "key-1")
        broken.stop()

        assert response.status_code == status.HTTP_201_CREATED
        (key,) = key_redis.keys()
        assert '"response":null' in str(key_redis.get(key))

    def test_expired_claim_does_not_touch_its_successor(
        self,
        client: TestClient,
        enqueue: MagicMock,
        key_redis: fakeredis.FakeRedis,
    ) -> None:
        """A request that took too long must not undo a newer one."""
        newer: list[str] = []

        def expire_and_send_again(*_: object) -> None:
            enqueue.side_effect = None
            key_redis.flushall()
            newer.append(_upload(client, "key-1").json()["batch_id"])

        enqueue.side_effect = expire_and_send_again
        _upload(client, "key-1")

        assert _upload(client, "key-1").json()["batch_id"] == newer[0]


class TestExpiry:
    """Claims never stay for good."""

    def test_every_state_has_an_expiry(
        self,
        client: TestClient,
        enqueue: MagicMock,
        key_redis: fakeredis.FakeRedis,
    ) -> None:
        """A crash blocks the key for minutes; a response is kept for a day."""
        running: list[int] = []
        enqueue.side_effect = lambda *_: running.extend(
            key_redis.ttl(key) for key in key_redis.scan_iter()
        )
        _upload(client, "key-1")

        assert 0 < running[0] <= 20 * 60
        (key,) = key_redis.keys()
        assert 23 * 3600 < key_redis.ttl(key) <= 24 * 3600


class TestRenewal:
    """A running request keeps its key, however long it takes."""

    @staticmethod
    def _renewals(monkeypatch: pytest.MonkeyPatch) -> asyncio.Event:
        """Renew all the time, and set an event after each renewal."""
        monkeypatch.setattr(idempotency, "RENEW_SECONDS", 0.01)
        loop = asyncio.get_running_loop()
        renewed = asyncio.Event()
        renew = idempotency._renew_claim

        def renew_and_tell(redis_key: str, claim: idempotency._Claim) -> None:
            renew(redis_key, claim)
            loop.call_soon_threadsafe(renewed.set)

        monkeypatch.setattr(idempotency, "_renew_claim", renew_and_tell)
        return renewed

    @pytest.mark.asyncio
    async def test_a_running_request_keeps_its_claim(
        self, key_redis: fakeredis.FakeRedis, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        renewed = self._renewals(monkeypatch)
        left: list[int] = []

        async def slow() -> str:
            (key,) = key_redis.keys()
            key_redis.expire(key, 5)
            # One renewal may already be on its way; the one after it is not
            for _ in range(2):
                renewed.clear()
                await asyncio.wait_for(renewed.wait(), timeout=5)
            left.append(key_redis.ttl(key))
            return "{}"

        await run_once("user", "key", [], slow)

        assert left[0] > 19 * 60
        (key,) = key_redis.keys()
        assert key_redis.ttl(key) > 23 * 3600

    @pytest.mark.asyncio
    async def test_renewal_ends_with_the_request(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        renewed = self._renewals(monkeypatch)

        async def until_renewed() -> str:
            await asyncio.wait_for(renewed.wait(), timeout=5)
            return "{}"

        await run_once("user", "key", [], until_renewed)
        # One that was under way when the request ended may still report
        await asyncio.sleep(0.05)
        renewed.clear()
        await asyncio.sleep(0.05)

        assert not renewed.is_set()

    @pytest.mark.parametrize(
        "held",
        [
            None,
            '{"owner":"other","fingerprint":"x","response":null}',
            '{"owner":"mine","fingerprint":"x","response":"{}"}',
        ],
        ids=["released", "taken over", "settled"],
    )
    def test_only_our_running_claim_is_renewed(
        self, key_redis: fakeredis.FakeRedis, held: str | None
    ) -> None:
        if held:
            key_redis.set("claim", held, ex=5)

        idempotency._renew_claim(
            "claim", idempotency._Claim(owner="mine", fingerprint="x")
        )

        assert key_redis.get("claim") == held
        assert key_redis.ttl("claim") == (5 if held else -2)

    def test_a_failed_renewal_does_not_fail_the_request(
        self, key_redis: fakeredis.FakeRedis
    ) -> None:
        claim = idempotency._Claim(owner="mine", fingerprint="x")
        with patch.object(
            key_redis, "transaction", side_effect=RedisConnectionError("down")
        ) as transaction:
            idempotency._renew_claim("claim", claim)

        transaction.assert_called_once()


class TestConfirm:
    """Nothing is queued by a request that no longer holds its key."""

    OTHER = '{"owner":"other","fingerprint":"x","response":null}'

    @staticmethod
    def _after_storing(meanwhile: Callable[[], object]) -> Any:
        """Do something once the files are stored, before they are queued."""
        store = ingest._store_files

        async def store_and_wait(*args: Any) -> Any:
            stored = await store(*args)
            meanwhile()
            return stored

        return patch.object(ingest, "_store_files", store_and_wait)

    def test_a_key_taken_over_queues_nothing(
        self,
        client: TestClient,
        enqueue: MagicMock,
        key_redis: fakeredis.FakeRedis,
        tmp_path: Path,
    ) -> None:
        def take_over() -> None:
            (key,) = key_redis.keys()
            key_redis.set(key, self.OTHER, ex=60)

        with self._after_storing(take_over):
            response = _upload(client, "key-1")

        assert response.status_code == status.HTTP_503_SERVICE_UNAVAILABLE
        assert "did not queue anything" in response.json()["detail"]
        enqueue.assert_not_called()
        assert list(tmp_path.iterdir()) == []
        (key,) = key_redis.keys()
        assert key_redis.get(key) == self.OTHER

    def test_an_expired_key_queues_nothing_and_stays_free(
        self, client: TestClient, enqueue: MagicMock, key_redis: fakeredis.FakeRedis
    ) -> None:
        """Nobody holds it, and taking it back could not be done safely."""
        with self._after_storing(key_redis.flushall):
            response = _upload(client, "key-1")

        assert response.status_code == status.HTTP_503_SERVICE_UNAVAILABLE
        assert key_redis.keys() == []
        enqueue.assert_not_called()
        assert _upload(client, "key-1").status_code == status.HTTP_201_CREATED
        enqueue.assert_called_once()

    def test_redis_out_of_reach_queues_nothing(
        self,
        client: TestClient,
        enqueue: MagicMock,
        key_redis: fakeredis.FakeRedis,
        tmp_path: Path,
    ) -> None:
        with patch.object(
            idempotency, "_extend_claim", side_effect=RedisConnectionError("down")
        ):
            response = _upload(client, "key-1")

        assert response.status_code == status.HTTP_503_SERVICE_UNAVAILABLE
        enqueue.assert_not_called()
        assert list(tmp_path.iterdir()) == []
        assert key_redis.keys() == []

    def test_a_claim_whose_reply_was_lost_is_released(
        self, client: TestClient, enqueue: MagicMock, key_redis: fakeredis.FakeRedis
    ) -> None:
        claim_key = idempotency._claim_key

        def claim_and_lose_the_reply(*args: Any) -> None:
            claim_key(*args)
            msg = "no reply"
            raise RedisConnectionError(msg)

        with patch.object(idempotency, "_claim_key", claim_and_lose_the_reply):
            response = _upload(client, "key-1")

        assert response.status_code == status.HTTP_503_SERVICE_UNAVAILABLE
        assert key_redis.keys() == []
        enqueue.assert_not_called()

    @pytest.mark.asyncio
    async def test_the_claim_gets_its_full_time_again(
        self, key_redis: fakeredis.FakeRedis
    ) -> None:
        left: list[int] = []

        async def about_to_expire() -> str:
            (key,) = key_redis.keys()
            key_redis.expire(key, 5)
            await confirm_claim()
            left.append(key_redis.ttl(key))
            return "{}"

        await run_once("user", "key", [], about_to_expire)

        assert left[0] > 19 * 60

    @pytest.mark.asyncio
    async def test_without_a_key_there_is_nothing_to_confirm(
        self, key_redis: fakeredis.FakeRedis
    ) -> None:
        async def nothing() -> str:
            return "{}"

        # Also after a request that had one
        await run_once("user", "key", [], nothing)
        key_redis.flushall()
        await confirm_claim()

        assert key_redis.keys() == []


class TestHeader:
    """Which keys are accepted, and when they are used."""

    @pytest.mark.parametrize(
        "key", ["", "a b", "x" * 129, "a/b", "a\tb", "{key}", "k\u00e9y".encode()]
    )
    def test_invalid_key(self, client: TestClient, key: str | bytes) -> None:
        """Length and characters are limited."""
        response = _upload(client, key)  # type: ignore[arg-type]

        assert response.status_code == status.HTTP_422_UNPROCESSABLE_CONTENT

    @pytest.mark.parametrize(
        "key", ["a", "x" * 128, "3f6c1a52-8d6e-4b0e-9a51-1f6d2c0f7a11", "A.b_c:d-1"]
    )
    def test_valid_key(self, client: TestClient, key: str) -> None:
        """UUIDs and similar identifiers work."""
        assert _upload(client, key).status_code == status.HTTP_201_CREATED

    def test_ignored_without_background_processing(
        self, client: TestClient, ingest_settings: Settings
    ) -> None:
        """That setup has no Redis, and clients may always send the header."""
        ingest_settings.enqueue_enabled = False
        with patch(GET_REDIS, side_effect=RedisConnectionError("none")):
            response = _upload(client, "key-1")

        assert response.status_code == status.HTTP_201_CREATED
        assert response.json()["tracked"] is False

    def test_browsers_on_other_origins_may_send_it(self) -> None:
        """The CORS preflight allows the header."""
        origin = "https://ui.example.com"
        with patch.object(settings, "cors_allowed_origins", [origin]):
            preflight_client = TestClient(create_app())

        response = preflight_client.options(
            "/api/v1/ingest",
            headers={
                "Origin": origin,
                "Access-Control-Request-Method": "POST",
                "Access-Control-Request-Headers": "Idempotency-Key",
            },
        )
        assert response.status_code == status.HTTP_200_OK
