"""Tests for JWKS caching and token verification in auth/cloudflare.py."""

from __future__ import annotations

import asyncio
import time
from collections.abc import Iterator
from datetime import datetime, timedelta, timezone
from unittest.mock import AsyncMock, MagicMock, patch

import httpx
import jwt
import pytest
import respx
from cryptography.hazmat.primitives import serialization
from cryptography.hazmat.primitives.asymmetric import rsa

from rag_processor.auth import cloudflare
from rag_processor.auth.cloudflare import (
    _jwks_cache,
    _JWKSCache,
    _parse_jwks_payload,
    clear_jwks_cache,
    verify_cloudflare_token,
)
from rag_processor.core.exceptions import AuthorizationError, ExternalServiceError

UTC = timezone.utc  # noqa: UP017  # Python 3.10 compat: datetime.UTC added in 3.11

TEST_TEAM_DOMAIN = "test-team.cloudflareaccess.com"
TEST_AUDIENCE = "test-audience-tag"
CERTS_URL = f"https://{TEST_TEAM_DOMAIN}/cdn-cgi/access/certs"
STALE_SECONDS = 86400


# ---------------------------------------------------------------------------
# Key generation helpers (shared across tests)
# ---------------------------------------------------------------------------


def _generate_keys() -> tuple[rsa.RSAPrivateKey, dict]:
    """Return (private_key, JWK dict) for RS256 test tokens."""
    import base64

    private_key = rsa.generate_private_key(public_exponent=65537, key_size=2048)
    pub = private_key.public_key().public_numbers()

    def _b64(n: int) -> str:
        data = n.to_bytes((n.bit_length() + 7) // 8, byteorder="big")
        return base64.urlsafe_b64encode(data).rstrip(b"=").decode()

    jwk = {
        "kty": "RSA",
        "kid": "cf-test-key",
        "use": "sig",
        "alg": "RS256",
        "n": _b64(pub.n),
        "e": _b64(pub.e),
    }
    return private_key, jwk


PRIVATE_KEY, PUBLIC_JWK = _generate_keys()


def _make_token(
    exp_delta: timedelta = timedelta(hours=1),
    audience: str = TEST_AUDIENCE,
    kid: str = "cf-test-key",
    include_kid: bool = True,
    **claims: object,
) -> str:
    """Sign a token. ``claims`` override the defaults; None removes a claim."""
    now = datetime.now(tz=UTC)
    payload: dict[str, object] = {
        "iss": f"https://{TEST_TEAM_DOMAIN}",
        "sub": "user-xyz",
        "aud": audience,
        "exp": int((now + exp_delta).timestamp()),
        "iat": int(now.timestamp()),
        "email": "cf@example.com",
        "groups": [],
        **claims,
    }
    payload = {name: value for name, value in payload.items() if value is not None}
    private_pem = PRIVATE_KEY.private_bytes(
        encoding=serialization.Encoding.PEM,
        format=serialization.PrivateFormat.PKCS8,
        encryption_algorithm=serialization.NoEncryption(),
    )
    headers = {"kid": kid} if include_kid else {}
    return jwt.encode(payload, private_pem, algorithm="RS256", headers=headers)


@pytest.fixture(autouse=True)
def reset_cache():
    clear_jwks_cache()
    yield
    clear_jwks_cache()


@pytest.fixture(autouse=True)
def mock_cf_settings():
    with patch("rag_processor.auth.cloudflare.settings") as m:
        m.cloudflare_enabled = True
        m.cloudflare_team_domain = TEST_TEAM_DOMAIN
        m.cloudflare_audience_tag = TEST_AUDIENCE
        m.jwks_stale_seconds = STALE_SECONDS
        yield m


# ---------------------------------------------------------------------------
# _JWKSCache unit tests
# ---------------------------------------------------------------------------


class TestJWKSCache:
    def test_empty_cache_is_invalid(self) -> None:
        cache = _JWKSCache()
        assert cache.is_valid() is False

    def test_populated_cache_within_ttl_is_valid(self) -> None:
        cache = _JWKSCache()
        cache.update({"keys": [PUBLIC_JWK]})
        assert cache.is_valid() is True

    def test_expired_cache_is_invalid(self) -> None:
        cache = _JWKSCache()
        cache.update({"keys": [PUBLIC_JWK]})
        # Simulate TTL expiry by backdating the timestamp
        cache.timestamp = time.time() - cache.ttl - 1
        assert cache.is_valid() is False

    def test_update_stores_data(self) -> None:
        cache = _JWKSCache()
        data = {"keys": [PUBLIC_JWK]}
        cache.update(data)
        assert cache.data == data
        assert cache.timestamp > 0

    def test_update_refreshes_timestamp(self) -> None:
        cache = _JWKSCache()
        cache.update({"keys": []})
        old_ts = cache.timestamp
        cache.update({"keys": [PUBLIC_JWK]})
        assert cache.timestamp >= old_ts

    def test_clear_empties_data(self) -> None:
        cache = _JWKSCache()
        cache.update({"keys": [PUBLIC_JWK]})
        cache.clear()
        assert cache.data == {}
        assert cache.timestamp == 0
        assert cache.is_valid() is False

    def test_clear_jwks_cache_helper(self) -> None:
        _jwks_cache.update({"keys": [PUBLIC_JWK]})
        assert _jwks_cache.is_valid() is True
        clear_jwks_cache()
        assert _jwks_cache.is_valid() is False


# ---------------------------------------------------------------------------
# verify_cloudflare_token -- cache pre-populated path
# ---------------------------------------------------------------------------


class TestVerifyCloudflareToken:
    @pytest.mark.anyio
    async def test_valid_token_returns_user_info(self) -> None:
        _jwks_cache.update({"keys": [PUBLIC_JWK]})
        token = _make_token()
        result = await verify_cloudflare_token(token)
        assert result["email"] == "cf@example.com"
        assert result["user_id"] == "user-xyz"
        # The WebSocket closes itself when this passes, so it must be the token's.
        assert result["expires_at"] - time.time() == pytest.approx(3600, abs=60)

    @pytest.mark.anyio
    async def test_expired_token_raises(self) -> None:
        _jwks_cache.update({"keys": [PUBLIC_JWK]})
        token = _make_token(exp_delta=timedelta(hours=-1))
        with pytest.raises(jwt.ExpiredSignatureError):
            await verify_cloudflare_token(token)

    @pytest.mark.anyio
    async def test_token_within_leeway_is_accepted(self) -> None:
        """Regression: WS path now shares the HTTP middleware's clock-skew leeway.

        A token expired by less than the leeway must be accepted, matching the
        middleware (previously verify_cloudflare_token used no leeway and would
        reject it).
        """
        _jwks_cache.update({"keys": [PUBLIC_JWK]})
        token = _make_token(exp_delta=timedelta(seconds=-3))
        result = await verify_cloudflare_token(token)
        assert result["email"] == "cf@example.com"

    @pytest.mark.anyio
    async def test_missing_kid_raises(self) -> None:
        _jwks_cache.update({"keys": [PUBLIC_JWK]})
        token = _make_token(include_kid=False)
        with pytest.raises(jwt.InvalidTokenError, match="missing key ID"):
            await verify_cloudflare_token(token)

    @pytest.mark.anyio
    async def test_unknown_kid_raises(self) -> None:
        _jwks_cache.update({"keys": [PUBLIC_JWK]})
        token = _make_token(kid="unknown-key")
        with pytest.raises(jwt.InvalidTokenError, match="not found in JWKS"):
            await verify_cloudflare_token(token)

    @pytest.mark.anyio
    async def test_wrong_audience_raises(self) -> None:
        _jwks_cache.update({"keys": [PUBLIC_JWK]})
        token = _make_token(audience="wrong-audience")
        with pytest.raises(jwt.InvalidAudienceError):
            await verify_cloudflare_token(token)

    @pytest.mark.anyio
    async def test_fetches_jwks_when_cache_empty(self) -> None:
        """When cache is empty the function should fetch from Cloudflare."""
        assert not _jwks_cache.is_valid()
        token = _make_token()
        mock_response = MagicMock()
        mock_response.json.return_value = {"keys": [PUBLIC_JWK]}
        mock_response.raise_for_status = (
            MagicMock()
        )  # sync: httpx.Response.raise_for_status is not async

        mock_client = AsyncMock()
        mock_client.__aenter__ = AsyncMock(return_value=mock_client)
        mock_client.__aexit__ = AsyncMock(return_value=None)
        mock_client.get = AsyncMock(return_value=mock_response)

        with patch(
            "rag_processor.auth.cloudflare.httpx.AsyncClient", return_value=mock_client
        ):
            result = await verify_cloudflare_token(token)

        assert result["email"] == "cf@example.com"
        mock_client.get.assert_awaited_once()
        assert _jwks_cache.is_valid()

    @pytest.mark.anyio
    async def test_key_rotation_forces_refresh_and_recovers(self) -> None:
        """A token signed with a rotated key recovers via a forced refresh.

        The cache is valid but lacks the token's signing key (Cloudflare
        rotated keys within the TTL). Resolution must force-refresh the JWKS
        once and succeed rather than rejecting a valid token.
        """
        # Valid cache that does not contain the token's signing key.
        _jwks_cache.update({"keys": []})
        assert _jwks_cache.is_valid()
        token = _make_token()

        mock_response = MagicMock()
        mock_response.json.return_value = {"keys": [PUBLIC_JWK]}
        mock_response.raise_for_status = MagicMock()

        mock_client = AsyncMock()
        mock_client.__aenter__ = AsyncMock(return_value=mock_client)
        mock_client.__aexit__ = AsyncMock(return_value=None)
        mock_client.get = AsyncMock(return_value=mock_response)

        with patch(
            "rag_processor.auth.cloudflare.httpx.AsyncClient", return_value=mock_client
        ):
            result = await verify_cloudflare_token(token)

        assert result["email"] == "cf@example.com"
        # The forced refresh must have hit Cloudflare exactly once.
        mock_client.get.assert_awaited_once()


class TestParseJWKSPayload:
    """The JWKS payload is validated at the trust boundary before caching."""

    def test_valid_payload_is_normalized(self) -> None:
        jwks, keys_count = _parse_jwks_payload({"keys": [PUBLIC_JWK]})
        assert jwks["keys"] == [PUBLIC_JWK]
        assert keys_count == 1

    @pytest.mark.parametrize(
        "payload",
        [
            "not-a-dict",
            {"keys": "not-a-list"},
            {"keys": ["not-a-dict"]},
            {"keys": [{"kty": "RSA"}]},  # missing string "kid"
            {"keys": [{"kid": 123}]},  # non-string "kid"
        ],
    )
    def test_malformed_payload_raises(self, payload: object) -> None:
        with pytest.raises(jwt.InvalidTokenError):
            _parse_jwks_payload(payload)


# ---------------------------------------------------------------------------
# JWKS refresh: cooldown, stale keys, concurrency
# ---------------------------------------------------------------------------


@pytest.fixture
def certs() -> Iterator[respx.Route]:
    """The certs endpoint, answering with the test key unless changed."""
    with respx.mock:
        yield respx.get(CERTS_URL).respond(json={"keys": [PUBLIC_JWK]})


def _age_cache(seconds: float) -> None:
    """Fill the cache with keys fetched ``seconds`` ago."""
    _jwks_cache.update({"keys": [PUBLIC_JWK]})
    _jwks_cache.timestamp = time.time() - seconds


class TestForcedRefreshCooldown:
    @pytest.mark.anyio
    async def test_made_up_key_ids_cause_one_fetch(self, certs: respx.Route) -> None:
        _jwks_cache.update({"keys": [PUBLIC_JWK]})
        for i in range(20):
            with pytest.raises(jwt.InvalidTokenError, match="not found in JWKS"):
                await verify_cloudflare_token(_make_token(kid=f"made-up-{i}"))
        assert certs.call_count == 1

    @pytest.mark.anyio
    async def test_known_keys_work_during_the_cooldown(
        self, certs: respx.Route
    ) -> None:
        _jwks_cache.update({"keys": [PUBLIC_JWK]})
        with pytest.raises(jwt.InvalidTokenError):
            await verify_cloudflare_token(_make_token(kid="made-up"))
        user = await verify_cloudflare_token(_make_token())
        assert user["email"] == "cf@example.com"
        assert certs.call_count == 1

    @pytest.mark.anyio
    async def test_rotated_key_is_found_once_the_cooldown_ends(
        self, certs: respx.Route
    ) -> None:
        _jwks_cache.update({"keys": []})
        certs.respond(json={"keys": []})
        with pytest.raises(jwt.InvalidTokenError):
            await verify_cloudflare_token(_make_token())

        certs.respond(json={"keys": [PUBLIC_JWK]})
        with pytest.raises(jwt.InvalidTokenError):
            await verify_cloudflare_token(_make_token())
        assert _jwks_cache.cooldown_until <= time.time() + 30
        _jwks_cache.cooldown_until = time.time() - 1

        user = await verify_cloudflare_token(_make_token())
        assert user["email"] == "cf@example.com"
        assert certs.call_count == 2


FAILURES = [
    pytest.param({"status_code": 503}, id="http-error"),
    pytest.param({"status_code": 200, "text": "<html>"}, id="not-json"),
    pytest.param({"status_code": 200, "json": {"keys": 1}}, id="wrong-shape"),
]


class TestCertsEndpointFailure:
    @pytest.mark.anyio
    @pytest.mark.parametrize("failure", FAILURES)
    async def test_expired_keys_serve_within_the_stale_window(
        self, certs: respx.Route, failure: dict[str, object]
    ) -> None:
        certs.respond(**failure)
        _age_cache(_jwks_cache.ttl + STALE_SECONDS - 60)

        for _ in range(5):
            user = await verify_cloudflare_token(_make_token())
            assert user["email"] == "cf@example.com"
        assert certs.call_count == 1

    @pytest.mark.anyio
    async def test_network_errors_count_as_failures(self, certs: respx.Route) -> None:
        certs.mock(side_effect=httpx.ConnectTimeout("timed out"))
        _age_cache(_jwks_cache.ttl + 60)
        user = await verify_cloudflare_token(_make_token())
        assert user["email"] == "cf@example.com"

    @pytest.mark.anyio
    async def test_keys_are_refused_after_the_stale_window(
        self, certs: respx.Route
    ) -> None:
        certs.respond(status_code=503)
        _age_cache(_jwks_cache.ttl + STALE_SECONDS + 1)
        with pytest.raises(ExternalServiceError) as raised:
            await verify_cloudflare_token(_make_token())
        assert raised.value.message == "Authentication service unavailable"

    @pytest.mark.anyio
    async def test_no_stale_window_means_no_grace(
        self, certs: respx.Route, mock_cf_settings: MagicMock
    ) -> None:
        mock_cf_settings.jwks_stale_seconds = 0
        certs.respond(status_code=503)
        _age_cache(_jwks_cache.ttl + 1)
        with pytest.raises(ExternalServiceError):
            await verify_cloudflare_token(_make_token())

    @pytest.mark.anyio
    async def test_expired_keys_are_replaced_when_the_endpoint_recovers(
        self, certs: respx.Route
    ) -> None:
        _age_cache(_jwks_cache.ttl + 60)
        certs.respond(status_code=503)
        await verify_cloudflare_token(_make_token())
        certs.respond(json={"keys": [PUBLIC_JWK]})
        _jwks_cache.cooldown_until = time.time() - 1

        await verify_cloudflare_token(_make_token())
        assert certs.call_count == 2
        assert _jwks_cache.is_valid()

    @pytest.mark.anyio
    async def test_without_any_keys_fetches_are_spaced_out(
        self, certs: respx.Route
    ) -> None:
        """A flood during an outage must not become a flood of fetches."""
        certs.respond(status_code=503)
        for _ in range(5):
            with pytest.raises(ExternalServiceError):
                await verify_cloudflare_token(_make_token())
        assert certs.call_count == 1

        certs.respond(json={"keys": [PUBLIC_JWK]})
        # The retry interval, far shorter than the cooldown, has passed.
        assert _jwks_cache.retry_at < _jwks_cache.cooldown_until
        _jwks_cache.retry_at = time.time() - 1
        user = await verify_cloudflare_token(_make_token())
        assert user["email"] == "cf@example.com"


class TestConcurrentLoads:
    @pytest.fixture(autouse=True)
    def lock_of_this_loop(self, monkeypatch: pytest.MonkeyPatch) -> None:
        """A contended asyncio.Lock belongs to one event loop for good."""
        monkeypatch.setattr(cloudflare, "_jwks_lock", asyncio.Lock())

    @pytest.mark.asyncio
    async def test_requests_queued_behind_a_failed_fetch_share_its_result(
        self, certs: respx.Route
    ) -> None:
        async def slow_failure(_request: httpx.Request) -> httpx.Response:
            await asyncio.sleep(0.05)
            return httpx.Response(503)

        certs.mock(side_effect=slow_failure)
        results = await asyncio.gather(
            *(verify_cloudflare_token(_make_token()) for _ in range(10)),
            return_exceptions=True,
        )
        assert [type(result) for result in results] == [ExternalServiceError] * 10
        assert certs.call_count == 1

    @pytest.mark.asyncio
    async def test_expired_keys_serve_while_a_refresh_is_running(
        self, certs: respx.Route
    ) -> None:
        asked = asyncio.Event()
        answer = asyncio.Event()

        async def wait_for_answer(_request: httpx.Request) -> httpx.Response:
            asked.set()
            await answer.wait()
            return httpx.Response(200, json={"keys": [PUBLIC_JWK]})

        certs.mock(side_effect=wait_for_answer)
        _age_cache(_jwks_cache.ttl + 60)
        refreshing = asyncio.create_task(verify_cloudflare_token(_make_token()))
        # respx counts a call only once it has been answered.
        async with asyncio.timeout(1):
            await asked.wait()

        async with asyncio.timeout(1):
            user = await verify_cloudflare_token(_make_token())
        assert user["email"] == "cf@example.com"
        assert not refreshing.done()

        answer.set()
        await refreshing
        assert certs.call_count == 1


# ---------------------------------------------------------------------------
# Claims of correctly signed tokens
# ---------------------------------------------------------------------------


class TestClaims:
    @pytest.fixture(autouse=True)
    def known_key(self) -> None:
        _jwks_cache.update({"keys": [PUBLIC_JWK]})

    @pytest.mark.anyio
    async def test_service_token_is_refused_by_name(self) -> None:
        """The shape Cloudflare issues for a service token."""
        token = _make_token(email=None, sub="", common_name="abc123.access")
        with pytest.raises(AuthorizationError, match="Service tokens"):
            await verify_cloudflare_token(token)

    @pytest.mark.anyio
    async def test_missing_claims_are_named_without_their_values(self) -> None:
        token = _make_token(email=None, sub="confidential-subject")
        with pytest.raises(jwt.InvalidTokenError) as raised:
            await verify_cloudflare_token(token)
        assert str(raised.value) == "Unexpected token claims: email"
