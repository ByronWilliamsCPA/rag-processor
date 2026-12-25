"""HTTP client for the downstream services."""

from __future__ import annotations

import time
from typing import TYPE_CHECKING, Any, NamedTuple, Self

import httpx

from rag_processor.models.job_errors import JobErrorCode
from rag_processor.pipelines.errors import PipelineError
from rag_processor.utils.logging import get_logger

if TYPE_CHECKING:
    from collections.abc import Mapping
    from pathlib import Path

    from rag_processor.core.pipeline_config import PipelineConfig

logger = get_logger(__name__)

CONNECT_TIMEOUT_SECONDS = 10.0
_MAX_LOGGED_BODY = 500

# For a request that must not run twice: failures that show the service did not
# take it.
_NOT_ACCEPTED_STATUSES = frozenset({429, 503})
_NOT_SENT_ERRORS = (httpx.ConnectError, httpx.ConnectTimeout, httpx.PoolTimeout)
# The service had the request and did not answer in time.
_NO_ANSWER_IN_TIME = (httpx.ReadTimeout, httpx.WriteTimeout)

# Any other error status means that something other than the expected service
# answered, or that it does not know us: wrong URL, login redirect, bad key.
_ERROR_CODE_BY_STATUS = {
    400: JobErrorCode.FILE_REJECTED,
    413: JobErrorCode.FILE_TOO_LARGE,
    415: JobErrorCode.FILE_REJECTED,
    422: JobErrorCode.PROCESSING_FAILED,
}


class _Failure(NamedTuple):
    """A request that failed for now.

    Attributes:
        problem (str): What went wrong, for the logs.
        may_retry (bool): Whether the request may be sent again.
        min_wait (float): Seconds the service asked us to wait.
        timed_out (bool): Whether the service did not finish the file in time.
        status (int | None): HTTP status, if the service answered.
    """

    problem: str
    may_retry: bool
    min_wait: float = 0.0
    timed_out: bool = False
    status: int | None = None


class ServiceClient:
    """Talks to one downstream service on behalf of one job.

    Retries temporary failures, including timeouts, and gives up when the job's
    time is used up.

    Args:
        config (PipelineConfig): The service to talk to.
        trace_id (str): Sent as `X-Correlation-ID`, to find the job in the
            service's logs.
        transport (httpx.BaseTransport | None): Replaces the network in tests.
    """

    def __init__(
        self,
        config: PipelineConfig,
        trace_id: str,
        *,
        transport: httpx.BaseTransport | None = None,
    ) -> None:
        self._config = config
        self._deadline = time.monotonic() + config.timeout
        headers = {"X-Correlation-ID": trace_id}
        if config.api_key:
            headers["X-API-Key"] = config.api_key
        # #CRITICAL: Security: following a redirect would send the file and the
        # API key to another host.
        # #VERIFY: redirects stay off (the httpx default) and count as an error.
        self._client = httpx.Client(
            base_url=config.url,
            headers=headers,
            transport=transport,
            follow_redirects=False,
        )

    def __enter__(self) -> Self:
        """Return the client itself.

        Returns:
            Self: This client.
        """
        return self

    def __exit__(self, *_exc: object) -> None:
        """Close the connections.

        Args:
            *_exc (object): Exception details, unused.
        """
        self._client.close()

    def upload(
        self,
        path: str,
        source: Path,
        filename: str,
        mime_type: str,
        *,
        params: Mapping[str, str] | None = None,
        data: Mapping[str, str] | None = None,
        repeatable: bool = True,
    ) -> httpx.Response:
        """Send a file as the multipart field `file`.

        Args:
            path (str): Request path.
            source (Path): File to send.
            filename (str): Name to give the file.
            mime_type (str): MIME type of the file.
            params (Mapping[str, str] | None): Query parameters.
            data (Mapping[str, str] | None): Extra form fields.
            repeatable (bool): False if processing the file twice would matter. It
                is then sent again only when the service cannot have taken it.

        Returns:
            httpx.Response: The successful response.
        """
        return self._request(
            "POST",
            path,
            (source, filename, mime_type),
            repeatable=repeatable,
            params=params,
            data=data,
        )

    def get(self, path: str) -> httpx.Response:
        """Send a GET request.

        Args:
            path (str): Request path.

        Returns:
            httpx.Response: The successful response.
        """
        return self._request("GET", path)

    def sleep(self, seconds: float) -> None:
        """Wait, but fail instead if the job would run out of time.

        Args:
            seconds (float): How long to wait.

        Raises:
            PipelineError: If less than `seconds` is left.
        """
        if seconds >= self._remaining():
            raise PipelineError(
                JobErrorCode.TIMEOUT, f"no result within {self._config.timeout} s"
            )
        time.sleep(seconds)

    def _remaining(self) -> float:
        """Return how much time the job has left.

        Returns:
            float: Seconds until the deadline. Negative once it has passed.
        """
        return self._deadline - time.monotonic()

    def _request(
        self,
        method: str,
        path: str,
        file: tuple[Path, str, str] | None = None,
        *,
        repeatable: bool = True,
        **kwargs: Any,
    ) -> httpx.Response:
        """Send a request, retrying temporary failures.

        Args:
            method (str): HTTP method.
            path (str): Request path.
            file (tuple[Path, str, str] | None): File to upload: path, name, type.
            repeatable (bool): Whether the service may receive the request twice.
            **kwargs (Any): Further arguments for `httpx.Client.request`.

        Returns:
            httpx.Response: The first successful response.

        Raises:
            PipelineError: If the request failed for good.
        """
        retries = self._config.retries
        backoff = retries.initial_delay
        attempt = 0
        while True:
            attempt += 1
            if self._remaining() <= 0:
                raise PipelineError(
                    JobErrorCode.TIMEOUT, f"{method} {path}: no time left"
                )
            outcome = self._attempt(method, path, file, repeatable=repeatable, **kwargs)
            if isinstance(outcome, httpx.Response):
                return outcome

            problem = f"{method} {path}: {outcome.problem}"
            if self._remaining() <= 0:
                raise PipelineError(JobErrorCode.TIMEOUT, problem)
            # Never sooner than the service asks, even beyond max_delay.
            wait = max(min(backoff, retries.max_delay), outcome.min_wait)
            if (
                not outcome.may_retry
                or attempt >= retries.max_attempts
                or wait >= self._remaining()
            ):
                code = (
                    JobErrorCode.TIMEOUT
                    if outcome.timed_out
                    else JobErrorCode.SERVICE_UNAVAILABLE
                )
                raise PipelineError(
                    code, f"{problem} (attempt {attempt})", status=outcome.status
                )
            logger.warning(
                "Service request failed; retrying",
                service=self._config.name,
                attempt=attempt,
                wait_seconds=wait,
                problem=problem,
            )
            time.sleep(wait)
            backoff *= retries.backoff_multiplier

    def _attempt(
        self,
        method: str,
        path: str,
        file: tuple[Path, str, str] | None,
        *,
        repeatable: bool,
        **kwargs: Any,
    ) -> httpx.Response | _Failure:
        """Send a request once and judge whether it may be sent again.

        Args:
            method (str): HTTP method.
            path (str): Request path.
            file (tuple[Path, str, str] | None): File to upload: path, name, type.
            repeatable (bool): Whether the service may receive the request twice.
            **kwargs (Any): Further arguments for `httpx.Client.request`.

        Returns:
            httpx.Response | _Failure: The successful response, or the temporary
            failure. A permanent error raises a PipelineError from `_check`.
        """
        # #ASSUME: Timing: a request that broke off may still be running in the
        # service. Prepare-Doc only repeats the work; a second Prepare-Audio job
        # would be transcribed, and billed, twice.
        # #VERIFY: callers pass repeatable=False where that matters.
        try:
            response = self._send(method, path, file, **kwargs)
        except httpx.TransportError as exc:
            return _Failure(
                f"{type(exc).__name__}: {exc}",
                may_retry=repeatable or isinstance(exc, _NOT_SENT_ERRORS),
                # A repeatable upload (Prepare-Doc) is processed while the request
                # waits, so silence means the file takes too long. A submit or a
                # status request only asks; silence there is an unavailable service.
                timed_out=file is not None
                and repeatable
                and isinstance(exc, _NO_ANSWER_IN_TIME),
            )
        status = response.status_code
        if status != 429 and not response.is_server_error:
            return self._check(response)
        return _Failure(
            _describe(response),
            may_retry=repeatable or status in _NOT_ACCEPTED_STATUSES,
            min_wait=_retry_after(response),
            status=status,
        )

    def _send(
        self,
        method: str,
        path: str,
        file: tuple[Path, str, str] | None,
        **kwargs: Any,
    ) -> httpx.Response:
        """Send one request.

        Args:
            method (str): HTTP method.
            path (str): Request path.
            file (tuple[Path, str, str] | None): File to upload: path, name, type.
            **kwargs (Any): Further arguments for `httpx.Client.request`.

        Returns:
            httpx.Response: The response, whatever its status.
        """
        # #CRITICAL: Timing: a request given all the time that is left can only be
        # tried once, and one given too little turns a slow success into a
        # failure. #VERIFY: each kind of request has its own cap, never beyond the
        # job's deadline. These are limits on silence, not on the whole transfer.
        remaining = max(self._remaining(), 0.001)
        cap = (
            self._config.poll_timeout if file is None else self._config.attempt_timeout
        )
        allowed = remaining if cap is None else min(cap, remaining)
        timeout = httpx.Timeout(allowed, connect=min(CONNECT_TIMEOUT_SECONDS, allowed))
        if file is None:
            return self._client.request(method, path, timeout=timeout, **kwargs)
        source, filename, mime_type = file
        with source.open("rb") as stream:
            return self._client.request(
                method,
                path,
                timeout=timeout,
                files={"file": (filename, stream, mime_type)},
                **kwargs,
            )

    def _check(self, response: httpx.Response) -> httpx.Response:
        """Turn an error status into a PipelineError.

        Args:
            response (httpx.Response): A response that is not worth retrying.

        Returns:
            httpx.Response: The same response, if it succeeded.

        Raises:
            PipelineError: If it did not.
        """
        if response.is_success:
            return response
        code = _ERROR_CODE_BY_STATUS.get(
            response.status_code, JobErrorCode.PIPELINE_NOT_CONFIGURED
        )
        if response.status_code == 400 and _says_too_large(response):
            code = JobErrorCode.FILE_TOO_LARGE
        raise PipelineError(code, _describe(response), status=response.status_code)


def form_bytes(filename: str, mime_type: str, data: Mapping[str, str]) -> int:
    """Return how many bytes an upload has besides the file itself.

    Args:
        filename (str): Name the file is sent with.
        mime_type (str): MIME type of the file.
        data (Mapping[str, str]): Extra form fields.

    Returns:
        int: Length of the request body with an empty file.
    """
    # Built as `upload` builds it, and never sent
    request = httpx.Request(
        "POST",
        "http://localhost",
        files={"file": (filename, b"", mime_type)},
        data=dict(data),
    )
    return int(request.headers["Content-Length"])


def json_object(response: httpx.Response) -> dict[str, Any]:
    """Parse a response body that must be a JSON object.

    Args:
        response (httpx.Response): A successful response.

    Returns:
        dict[str, Any]: The parsed body.

    Raises:
        PipelineError: If the body is anything else, which means that the URL
            points at a different service.
    """
    try:
        body = response.json()
    except ValueError:
        body = None
    if not isinstance(body, dict):
        raise PipelineError(
            JobErrorCode.PIPELINE_NOT_CONFIGURED,
            f"expected a JSON object: {_describe(response)}",
        )
    return body


def _describe(response: httpx.Response) -> str:
    """Describe a response for the logs.

    Args:
        response (httpx.Response): The response.

    Returns:
        str: Status and the start of the body.
    """
    return f"HTTP {response.status_code}: {response.text[:_MAX_LOGGED_BODY]}"


def _says_too_large(response: httpx.Response) -> bool:
    """Tell whether a 400 is about the size of the file.

    Prepare-Doc answers 400, not 413, for a file over its limit.

    Args:
        response (httpx.Response): A 400 response.

    Returns:
        bool: True if the body's error code is `file_too_large`.
    """
    try:
        body = response.json()
    except ValueError:
        return False
    error = body.get("error") if isinstance(body, dict) else None
    return isinstance(error, dict) and error.get("error") == "file_too_large"


def _retry_after(response: httpx.Response) -> float:
    """Read how long the service asks us to wait.

    Args:
        response (httpx.Response): A 429 or 5xx response.

    Returns:
        float: Seconds from `Retry-After`, or 0 if absent or given as a date.
    """
    value = response.headers.get("Retry-After", "")
    return float(value) if value.isdecimal() else 0.0
