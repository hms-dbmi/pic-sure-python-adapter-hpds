"""HTTP transport for the PIC-SURE adapter.

``RequestBody`` is a JSON request body. It is always an object, because
no PIC-SURE route takes a bare array or scalar. ``JsonBody`` is a decoded
response body, an object or an array. Most routes answer with an object,
but ``/picsure/dictionary/facets`` and
``/picsure/operations/dataset/named`` answer with a top-level array, so a
general accessor cannot promise a ``dict``.

Two request deadlines are kept separate. ``DATA_TIMEOUT_SECONDS`` is the
per-request deadline for real work such as a count, a participant
download, or an export poll. Thirty seconds was too tight, since a large
dataset legitimately takes minutes to assemble server-side, so the default
is ten minutes; the ``timeout`` argument of :class:`PicSureClient`
overrides it. ``VALIDATION_TIMEOUT_SECONDS`` is the deadline for a single
connect-time request that proves the deployment is reachable and the
token is good. It stays short so a mistyped hostname that accepts TCP but
never answers fails in seconds rather than waiting out the data deadline.
"""

from __future__ import annotations

import contextlib
import json
import os
import ssl
import time
from collections.abc import Iterator
from contextlib import contextmanager
from datetime import datetime, timezone
from typing import TYPE_CHECKING, Any, TypeAlias, TypedDict

import httpx

from picsure._dev.events import Event
from picsure._dev.redaction import body_is_sensitive
from picsure._transport.errors import (
    TransportAuthenticationError,
    TransportBackendNotConfiguredError,
    TransportConnectionError,
    TransportConsentDeniedError,
    TransportConsentLookupError,
    TransportError,
    TransportNotFoundError,
    TransportRateLimitError,
    TransportResultNotReadyError,
    TransportServerError,
    TransportServiceBusyError,
    TransportTLSError,
    TransportValidationError,
)
from picsure._transport.secret import SecretToken, as_secret_token
from picsure.errors import (
    EmptyBodyError,
    PicSureQueryError,
    PicSureTLSError,
    PicSureValidationError,
)

if TYPE_CHECKING:
    from pathlib import Path

    from picsure._dev.config import DevConfig

RequestBody: TypeAlias = dict[str, Any]

JsonObject: TypeAlias = dict[str, Any]
JsonArray: TypeAlias = list[Any]
JsonBody: TypeAlias = JsonObject | JsonArray

_MAX_RETRIES = 1

DATA_TIMEOUT_SECONDS = 600.0
VALIDATION_TIMEOUT_SECONDS = 15.0

_CHUNK_BYTES = 64 * 1024

# Env var controlling TLS certificate verification, used only when the caller
# does not pass an explicit ``verify`` to connect()/PicSureClient. Accepts a
# CA-bundle path, or a boolean-ish string ("false"/"0"/"no" disables checking).
# Disabling verification is for local/self-signed deployments only.
_SSL_VERIFY_ENV = "PICSURE_SSL_VERIFY"


def _resolve_verify(verify: bool | str | None) -> bool | ssl.SSLContext:
    """Resolve the httpx ``verify`` argument.

    Precedence: an explicit ``verify`` wins; otherwise fall back to the
    ``PICSURE_SSL_VERIFY`` env var; otherwise verify (the secure default).
    A string that is not a boolean keyword is treated as a CA-bundle path
    and must exist, so a typo fails naming the path instead of surfacing
    httpx's bare ``FileNotFoundError``.

    A path is turned into an :class:`ssl.SSLContext` here rather than
    passed through, because httpx 0.28 deprecates ``verify=<str>``.  What
    the caller may pass is unchanged.

    Raises:
        PicSureValidationError: If a CA-bundle path does not exist.
        PicSureTLSError: If it exists but cannot be loaded as a CA bundle.
    """
    if isinstance(verify, str):
        return _ca_bundle_context(verify, source=f"verify={verify!r}")
    if verify is not None:
        return verify
    raw = os.environ.get(_SSL_VERIFY_ENV)
    if raw is None or raw == "":
        return True
    lowered = raw.strip().lower()
    if lowered in ("false", "0", "no", "off"):
        return False
    if lowered in ("true", "1", "yes", "on"):
        return True
    return _ca_bundle_context(raw, source=f"{_SSL_VERIFY_ENV}={raw!r}")


def _ca_bundle_context(path: str, *, source: str) -> ssl.SSLContext:
    """Build an SSL context trusting the CA bundle at ``path``.

    ``source`` names where the value came from, the ``verify`` argument
    or the env var, so the reader knows which one to fix.  A directory
    is accepted: OpenSSL takes a hashed CA directory as well as a file.

    Raises:
        PicSureValidationError: If the path does not exist.
        PicSureTLSError: If the path exists but OpenSSL cannot load a
            certificate from it, because it is not PEM, is empty, or
            cannot be read.
    """
    if not os.path.exists(path):
        raise PicSureValidationError(
            f"The CA bundle {path!r} does not exist, so TLS verification "
            f"cannot be configured (from {source}). Point it at a PEM file "
            f"(or an OpenSSL CA directory) that this machine can read, pass "
            f"verify=True to use the system trust store, or verify=False to "
            f"skip verification on a self-signed deployment."
        )
    try:
        if os.path.isdir(path):
            return ssl.create_default_context(capath=path)
        return ssl.create_default_context(cafile=path)
    except (ssl.SSLError, OSError) as exc:
        raise PicSureTLSError(
            f"The CA bundle {path!r} could not be loaded, so TLS verification "
            f"cannot be configured (from {source}): {exc}. Point it at a PEM "
            f"file (or an OpenSSL CA directory) that this machine can read, "
            f"pass verify=True to use the system trust store, or verify=False "
            f"to skip verification on a self-signed deployment."
        ) from exc


# Transport failures where the request provably never reached the server --
# or never finished being sent -- so re-sending cannot double-execute even a
# non-idempotent POST:
#   - ConnectError / ConnectTimeout: no connection was ever established.
#   - PoolTimeout: the request never left the local connection pool.
#   - WriteError: sending the request failed part-way (e.g. EPIPE on a stale
#     pooled connection the server killed with RST); the server cannot
#     process a request it never fully received.
_PRE_SEND_FAILURES = (
    httpx.ConnectError,
    httpx.ConnectTimeout,
    httpx.PoolTimeout,
    httpx.WriteError,
)

# Deterministic configuration or client-side errors where a retry cannot
# change the outcome: a proxy refusing the connection, a base URL whose
# scheme httpx does not support, a request httpx itself considers malformed.
_NO_RETRY_FAILURES = (
    httpx.ProxyError,
    httpx.UnsupportedProtocol,
    httpx.LocalProtocolError,
)


def _server_disconnected_before_response(exc: httpx.RemoteProtocolError) -> bool:
    """True for the stale pooled keep-alive symptom.

    httpcore uses this exact wording only when the server closed the
    connection before sending any part of a response -- meaning the request
    was never processed.  Every other ``RemoteProtocolError`` (truncated
    body, malformed response) arrives *after* the server received -- and may
    have executed -- the request, so it must not be blindly re-sent for
    non-GETs.  If a future httpcore rewords the message this degrades
    safely: non-GETs simply stop retrying this case.
    """
    return str(exc).startswith("Server disconnected")


def _certificate_verification_failure(
    exc: BaseException,
) -> ssl.SSLCertVerificationError | None:
    """Return the certificate-verification error underlying ``exc``, if any.

    httpx does not expose TLS failures as a distinct exception type: an
    untrusted certificate arrives as an ``httpx.ConnectError`` wrapping an
    ``ssl.SSLCertVerificationError``.  Walk the ``__cause__`` /
    ``__context__`` chain to find it, guarding against a cycle.
    """
    seen: set[int] = set()
    current: BaseException | None = exc
    while current is not None and id(current) not in seen:
        seen.add(id(current))
        if isinstance(current, ssl.SSLCertVerificationError):
            return current
        current = current.__cause__ or current.__context__
    return None


def _tls_failure_message(host: str, reason: ssl.SSLCertVerificationError) -> str:
    """Explain a certificate rejection and how to get past it."""
    return (
        f"TLS certificate verification failed for {host}: {reason}. The server's "
        "certificate is not trusted by this machine, so no request was sent. If "
        "this is a local or self-signed deployment, pass verify=False to "
        "picsure.connect() (or set PICSURE_SSL_VERIFY=false). To trust a private "
        'CA, pass verify="/path/to/ca-bundle.pem" (or set PICSURE_SSL_VERIFY to '
        "that path)."
    )


def _should_retry(exc: httpx.TransportError, *, resend_after_send: bool) -> bool:
    """Whether a failed request is safe to send again.

    Safe for every request when it provably never reached the server;
    otherwise only when ``resend_after_send`` allows it, since the server
    may already have processed the request.  A rejected certificate is
    deterministic and never retried.

    Args:
        exc: The transport failure the attempt ended in.
        resend_after_send: Whether a request the server may already have
            received may be sent again.  The callers pass ``True`` only
            for a GET that has not opted out.
    """
    if _certificate_verification_failure(exc) is not None:
        return False
    if isinstance(exc, _NO_RETRY_FAILURES):
        return False
    if isinstance(exc, _PRE_SEND_FAILURES):
        return True
    if isinstance(
        exc, httpx.RemoteProtocolError
    ) and _server_disconnected_before_response(exc):
        return True
    # ReadError, ReadTimeout, WriteTimeout, CloseError, truncated-body
    # RemoteProtocolError, ...: the request was fully sent and the failure
    # happened while receiving the response.
    return resend_after_send


def _connection_failure_message(exc: httpx.TransportError) -> str:
    """Build the ``TransportConnectionError`` message for a failure."""
    if isinstance(
        exc, httpx.RemoteProtocolError
    ) and _server_disconnected_before_response(exc):
        return (
            "Server closed the connection before responding "
            f"(stale pooled connection): {exc}"
        )
    if isinstance(exc, httpx.TimeoutException):
        return f"Request timed out: {exc}"
    if isinstance(exc, (httpx.ReadError, httpx.WriteError, httpx.CloseError)):
        return (
            "Network error on an established connection (possibly a stale "
            f"pooled connection closed by the server): {exc}"
        )
    return str(exc) or type(exc).__name__


def _connection_error(exc: httpx.TransportError, host: str) -> TransportConnectionError:
    """Build the transport error for a request that got no response."""
    certificate_failure = _certificate_verification_failure(exc)
    if certificate_failure is not None:
        return TransportTLSError(_tls_failure_message(host, certificate_failure))
    return TransportConnectionError(_connection_failure_message(exc))


def _package_version() -> str:
    """Return the installed ``picsure`` version, or ``"unknown"``."""
    from importlib.metadata import PackageNotFoundError, version

    try:
        return version("picsure")
    except PackageNotFoundError:  # pragma: no cover - only when not installed
        return "unknown"


def _user_agent(client_type: str) -> str:
    """Build a User-Agent identifying the calling adapter and its version.

    ``"PYTHON_ADAPTER"`` -> ``"picsure-python-adapter/<version>"``;
    ``"R_ADAPTER"`` -> ``"picsure-r-adapter/<version>"``.
    """
    product = client_type.lower().replace("_", "-")
    return f"picsure-{product}/{_package_version()}"


def _decode_json(response: httpx.Response, path: str) -> JsonBody:
    """Decode a response body as a JSON object or array.

    ``httpx.Response.json`` is typed ``Any``, so a ``dict`` return
    annotation on the accessors above was unenforced, and wrong, since
    two PIC-SURE routes answer with a top-level array.  Narrowing here
    makes the union the accessors advertise a checked fact rather than a
    claim, and turns a scalar or ``null`` top level into a stated failure
    instead of an ``AttributeError`` in whichever service indexed it.

    Raises:
        EmptyBodyError: If the body is empty or whitespace only.
        PicSureQueryError: If the body is not JSON, or decodes to
            something other than an object or an array.  The decoder's
            own ``ValueError`` is kept as the cause, so the failure stays
            inside the public hierarchy and a caller wrapping the call in
            ``except PicSureError`` still catches it.
    """
    if not response.content.strip():
        raise EmptyBodyError(
            response.status_code,
            f"{path} returned an empty body; expected a JSON object or an array.",
        )
    try:
        payload = response.json()
    except ValueError as exc:
        raise PicSureQueryError(
            f"{path} returned a body that is not JSON: {exc}"
        ) from exc
    if isinstance(payload, (dict, list)):
        return payload
    raise PicSureQueryError(
        f"{path} returned a JSON {type(payload).__name__} at the top level; "
        f"expected an object or an array."
    )


def json_object(payload: JsonBody, *, path: str) -> JsonObject:
    """Narrow a decoded JSON body to an object, or say what arrived instead.

    For the routes whose contract is a single object.  Raising
    :class:`~picsure.errors.PicSureQueryError` keeps an unexpected array
    inside the public hierarchy, so a caller wrapping the call in
    ``except PicSureError`` still catches it.
    """
    if isinstance(payload, dict):
        return payload
    raise PicSureQueryError(
        f"{path} returned a JSON array at the top level; expected an object."
    )


def _mark_emitted(exc: BaseException) -> BaseException:
    # Tag exceptions whose failure has already been recorded as a dev-mode
    # error event so @timed wrappers higher up the stack don't double-emit.
    exc._picsure_dev_emitted = True  # type: ignore[attr-defined]
    return exc


class PicSureClient:
    """HTTP client for PIC-SURE API calls.

    Wraps httpx.Client with Bearer token auth, retries on 5xx and
    connection errors, and translation to internal transport exceptions.
    """

    def __init__(
        self,
        base_url: str,
        token: str | SecretToken = "",
        dev_config: DevConfig | None = None,
        session_id: str = "",
        client_type: str = "PYTHON_ADAPTER",
        verify: bool | str | None = None,
        timeout: float | None = None,
    ) -> None:
        """Build the client and its one long-lived httpx.Client.

        ``token`` is wrapped in a :class:`SecretToken`, which renders as
        a placeholder, and the original binding is then deleted so the
        parameter drops out of any rendered frame.  This matters here
        because ``_resolve_verify`` below raises on a CA-bundle path
        that does not exist, putting this frame on a traceback the user
        sees.  For the same reason the ``Authorization`` header is built
        into the mapping handed to httpx rather than added to the
        ``headers`` local first: that local would be rendered by any
        traceback showing this frame, whereas ``httpx.Headers`` redacts
        ``authorization`` in its own repr, so the value is safe once it
        is inside the client.

        Args:
            base_url: Deployment root the paths are resolved against.
            token: PIC-SURE API token, as a ``str`` or an already-wrapped
                :class:`SecretToken`.  Empty for open-access use.
            dev_config: Developer-mode event sink, or ``None``.
            session_id: Correlation id sent as ``X-Session-Id``.
            client_type: Calling adapter, sent as ``X-Client-Type``.
            verify: TLS verification, resolved by :func:`_resolve_verify`.
            timeout: Per-request deadline for data operations.
        """
        secret = as_secret_token(token)
        del token

        # BDC's API gateway routes auth based on a "request-source" header:
        # "Authorized" when a bearer token is present, "Open" otherwise.
        # Without it, authorized endpoints (e.g. /hpds/auth/query/sync) can
        # reject tokens that are otherwise valid on PSAMA or the data-dictionary.
        headers = {
            "Content-Type": "application/json",
            "request-source": "Authorized" if secret else "Open",
            # Correlation headers consumed by the backend's AuditLoggingFilter:
            # X-Client-Type identifies the calling adapter; User-Agent carries
            # the same information in the standard slot. X-Session-Id ties every
            # request in this session together (the server otherwise falls back
            # to a hash of IP + User-Agent, which is not per-user).
            "X-Client-Type": client_type,
            "User-Agent": _user_agent(client_type),
        }
        if session_id:
            headers["X-Session-Id"] = session_id
        self._timeout = DATA_TIMEOUT_SECONDS if timeout is None else timeout
        self._http = httpx.Client(
            base_url=base_url,
            headers=(
                {**headers, "Authorization": f"Bearer {secret.reveal()}"}
                if secret
                else headers
            ),
            timeout=self._timeout,
            verify=_resolve_verify(verify),
        )
        self._host = self._http.base_url.host
        self._dev_config = dev_config

    @property
    def timeout(self) -> float:
        """The per-request deadline in seconds for data operations.

        A service that waits on a server-side job reads this as the
        wall-clock budget for the whole wait, so the one ``timeout`` a
        caller configures bounds both a single request and a polled
        operation.
        """
        return self._timeout

    def get_json(
        self,
        path: str,
        *,
        timeout: float | None = None,
        retry: bool = True,
        resend_after_send: bool = True,
    ) -> JsonBody:
        """Send GET request and return the parsed JSON object or array.

        Args:
            path: Request path, relative to the client's base URL.
            timeout: Per-request deadline in seconds, overriding the
                session-wide one.  Used by the connect-time validation
                call, which must fail fast on an unreachable host rather
                than wait out the long data deadline.
            retry: Whether a transport failure or 5xx may be sent once
                more.  ``False`` caps the call at a single attempt, so a
                caller's deadline is the whole cost of the call.
            resend_after_send: Whether a failure the server may already
                have seen, a 5xx or a transport failure after the request
                was sent, may be sent once more.  ``False`` keeps the
                resend to failures where the request provably never
                reached the server, the policy a POST always gets, for a
                caller that runs its own retry loop.

        Returns:
            The decoded body.  Callers that require an object should pass
            it through :func:`json_object` rather than assume the shape.

        Raises:
            PicSureQueryError: If the body is not JSON, or decodes to
                something other than an object or an array.
        """
        response = self._request(
            "GET",
            path,
            retry=retry,
            resend_after_send=resend_after_send,
            **_timeout_kwargs(timeout),
        )
        return _decode_json(response, path)

    def get_text(
        self,
        path: str,
        *,
        timeout: float | None = None,
        retry: bool = True,
    ) -> str:
        """Send GET request and return the response body as text.

        For routes that answer in plain text rather than JSON, such as the
        gateway's ``/system/status``.

        Args:
            path: Request path, relative to the client's base URL.
            timeout: Per-request deadline in seconds, overriding the
                session-wide one.
            retry: Whether a transport failure or 5xx may be sent once
                more.  ``False`` caps the call at a single attempt.

        Returns:
            The decoded body, unmodified.
        """
        response = self._request("GET", path, retry=retry, **_timeout_kwargs(timeout))
        return response.text

    def post_json(self, path: str, body: RequestBody | None = None) -> JsonBody:
        """Send POST request with JSON body and return parsed JSON.

        See :meth:`get_json` for the return contract.
        """
        response = self._request("POST", path, json=body)
        return _decode_json(response, path)

    def put_json(self, path: str, body: RequestBody | None = None) -> JsonBody:
        """Send PUT request with JSON body and return parsed JSON.

        See :meth:`get_json` for the return contract.
        """
        response = self._request("PUT", path, json=body)
        return _decode_json(response, path)

    def post_raw(self, path: str, body: RequestBody | None = None) -> bytes:
        """Send POST request with JSON body and return raw response bytes.

        Use this for endpoints that return non-JSON data (CSV, PFB, etc.).
        """
        response = self._request("POST", path, json=body)
        return response.content

    @contextmanager
    def post_raw_stream(
        self,
        path: str,
        body: RequestBody | None = None,
    ) -> Iterator[httpx.Response]:
        """POST JSON body and stream the response without buffering it.

        See :meth:`_raw_stream` for the contract.  Only a failure where
        the request provably never reached the server is retried, because
        a POST may have executed on the server otherwise.
        """
        with self._raw_stream(
            "POST", path, body=body, resend_after_send=False
        ) as response:
            yield response

    def post_raw_to_file(
        self,
        path: str,
        target: Path,
        body: RequestBody | None = None,
    ) -> None:
        """POST a JSON body and stream the response to ``target`` on disk.

        See :meth:`_raw_to_file` for the contract.

        Args:
            path: Request path, relative to the client's base URL.
            target: Final path to write.  Its parent must exist.
            body: JSON request body.

        Raises:
            TransportError: Same mapping as :meth:`post_raw_stream`.
            OSError: If the staging file cannot be written or promoted.
        """
        self._raw_to_file("POST", path, target, body=body, resend_after_send=False)

    def get_raw_to_file(
        self,
        path: str,
        target: Path,
        *,
        resend_after_send: bool = True,
    ) -> None:
        """Send a body-less GET and stream the response to ``target`` on disk.

        See :meth:`_raw_to_file` for the contract.

        Args:
            path: Request path, relative to the client's base URL.
            target: Final path to write.  Its parent must exist.
            resend_after_send: Whether a transport failure after the
                request was sent may be sent once more.  ``False`` keeps
                the resend to failures where the request provably never
                reached the server, as :meth:`post_raw_to_file` does.  A
                4xx or 5xx is never resent on the streaming path.

        Raises:
            TransportError: Same mapping as :meth:`post_raw_stream`.
            OSError: If the staging file cannot be written or promoted.
        """
        self._raw_to_file(
            "GET", path, target, body=None, resend_after_send=resend_after_send
        )

    @contextmanager
    def _raw_stream(
        self,
        method: str,
        path: str,
        *,
        body: RequestBody | None,
        resend_after_send: bool,
    ) -> Iterator[httpx.Response]:
        """Send one request and stream the response without buffering it.

        Yields an :class:`httpx.Response` with an un-read body.  Callers
        iterate over ``response.iter_bytes()`` inside the ``with`` block;
        the response is closed on exit.

        Error handling matches :meth:`_request`: 4xx/5xx are translated
        to transport exceptions *before* the context manager yields, so
        callers don't need to re-check the status code.  The response
        body for the error mapping is read eagerly (it's small), but the
        success-path body is left as a live stream.  A transport failure
        while the caller drains the stream is translated to
        :class:`TransportConnectionError` as well, so no raw httpx
        exception escapes this context manager.  A failure where the
        request provably never reached the server is retried once; one
        after the request was sent is retried only when
        ``resend_after_send`` allows it, and a 4xx or 5xx never is.

        Developer-mode accounting also matches :meth:`_request`: every
        failed attempt emits an ``error`` event, a 4xx/5xx emits an
        ``http`` event carrying the status before its ``error`` event,
        and every raised exception is marked as already recorded.  The
        attempt that produced the yielded response is stored in
        ``response.extensions["picsure_retry"]`` so the caller can report
        it on the event it emits for the streamed body.

        Args:
            method: HTTP method.
            path: Request path, relative to the client's base URL.
            body: JSON request body, or ``None`` to send none.
            resend_after_send: Whether a transport failure after the
                request was sent may be sent once more.
        """
        last_exc: Exception | None = None

        for attempt in range(_MAX_RETRIES + 1):
            start = time.monotonic()
            stream_cm = self._http.stream(method, path, json=body)
            try:
                response = stream_cm.__enter__()
            except httpx.TransportError as exc:
                last_exc = exc
                self._emit_error(method, path, attempt, start, type(exc).__name__)
                if (
                    _should_retry(exc, resend_after_send=resend_after_send)
                    and attempt < _MAX_RETRIES
                ):
                    continue
                raise _mark_emitted(_connection_error(exc, self._host)) from exc

            status = response.status_code

            if status >= 400:
                try:
                    response.read()
                    body_text = response.text
                except httpx.TransportError as exc:
                    body_text = f"<error body unavailable: {exc}>"
                finally:
                    stream_cm.__exit__(None, None, None)
                self._emit_http(
                    method,
                    path,
                    body,
                    response,
                    bytes_received=_response_bytes(response),
                    retry=attempt,
                    start=start,
                )
                error = _status_error(status, body_text, response)
                self._emit_error(method, path, attempt, start, type(error).__name__)
                raise _mark_emitted(error)

            response.extensions["picsure_retry"] = attempt
            try:
                yield response
            except httpx.TransportError as exc:
                error = TransportConnectionError(
                    f"Connection failed while streaming the response: {exc}"
                )
                self._emit_error(method, path, attempt, start, type(error).__name__)
                raise _mark_emitted(error) from exc
            finally:
                stream_cm.__exit__(None, None, None)
            return

        raise TransportConnectionError("Request failed after retries") from last_exc

    def _raw_to_file(
        self,
        method: str,
        path: str,
        target: Path,
        *,
        body: RequestBody | None,
        resend_after_send: bool,
    ) -> None:
        """Send one request and stream the response to ``target`` on disk.

        The buffered counterpart, :meth:`post_raw`, holds the whole
        response in memory; with a ten-minute deadline a participant
        download can be large enough that buffering it kills the kernel
        with no error at all.  This method never holds more than one
        chunk: bytes go to ``<target>.part`` as they arrive and
        :func:`os.replace` promotes that to ``target`` only once the body
        is complete, so a failed download never leaves a truncated file
        at the real path.

        Emits the developer-mode ``http`` event for the download only
        once the file sits at ``target``, sized by the byte count written
        rather than ``len(response.content)``, which a streamed response
        does not have.  A failure anywhere, the rename included, emits an
        ``error`` event instead, unless :meth:`_raw_stream` already
        recorded it as a transport failure.

        Args:
            method: HTTP method.
            path: Request path, relative to the client's base URL.
            target: Final path to write.  Its parent must exist.
            body: JSON request body, or ``None`` to send none.
            resend_after_send: Forwarded to :meth:`_raw_stream`.

        Raises:
            TransportError: Same mapping as :meth:`_raw_stream`.
            OSError: If the staging file cannot be written or promoted.
        """
        part_path = target.with_suffix(target.suffix + ".part")
        start = time.monotonic()
        try:
            with (
                self._raw_stream(
                    method, path, body=body, resend_after_send=resend_after_send
                ) as response,
                open(part_path, "wb") as out,
            ):
                written = 0
                for chunk in response.iter_bytes(chunk_size=_CHUNK_BYTES):
                    if chunk:
                        written += out.write(chunk)
            os.replace(part_path, target)
        except BaseException as exc:
            if not getattr(exc, "_picsure_dev_emitted", False):
                self._emit_error(method, path, 0, start, type(exc).__name__)
            _remove_partial(part_path)
            raise
        self._emit_http(
            method,
            path,
            body,
            response,
            bytes_received=written,
            retry=int(response.extensions.get("picsure_retry", 0)),
            start=start,
        )

    def _request(
        self,
        method: str,
        path: str,
        *,
        retry: bool = True,
        resend_after_send: bool = True,
        **kwargs: object,
    ) -> httpx.Response:
        """Send one request, retrying once where a resend is safe.

        Args:
            method: HTTP method.
            path: Request path, relative to the client's base URL.
            retry: ``False`` allows a single attempt regardless of method.
            resend_after_send: ``False`` treats a GET like a POST: it is
                resent only when it provably never reached the server.
                It has no effect on any other method.
            kwargs: Forwarded to ``httpx.Client.request``.

        Raises:
            TransportError: The failure the last attempt ended in.
        """
        last_exc: Exception | None = None
        raw_body = kwargs.get("json")
        body = raw_body if isinstance(raw_body, dict) else None
        max_retries = _MAX_RETRIES if retry else 0
        resend_received = method == "GET" and resend_after_send

        for attempt in range(max_retries + 1):
            start = time.monotonic()
            try:
                response = self._http.request(method, path, **kwargs)  # type: ignore[arg-type]
            except httpx.TransportError as exc:
                last_exc = exc
                self._emit_error(method, path, attempt, start, type(exc).__name__)
                if (
                    _should_retry(exc, resend_after_send=resend_received)
                    and attempt < max_retries
                ):
                    continue
                raise _mark_emitted(_connection_error(exc, self._host)) from exc

            self._emit_http(
                method,
                path,
                body,
                response,
                bytes_received=_response_bytes(response),
                retry=attempt,
                start=start,
            )

            status = response.status_code

            if 400 <= status < 500:
                try:
                    _raise_for_status(status, response.text, response)
                except TransportError as exc:
                    self._emit_error(method, path, attempt, start, type(exc).__name__)
                    _mark_emitted(exc)
                    raise

            if status >= 500:
                error = _status_error(status, response.text, response)
                if (
                    _is_resendable_server_error(
                        error, resend_after_send=resend_received
                    )
                    and attempt < max_retries
                ):
                    continue
                self._emit_error(method, path, attempt, start, type(error).__name__)
                raise _mark_emitted(error)

            return response

        raise TransportConnectionError("Request failed after retries") from last_exc

    def close(self) -> None:
        """Close the underlying HTTP client.  Safe to call more than once."""
        # httpx.Client.close() is itself idempotent, but be explicit so
        # callers can rely on the Session-level contract.
        self._http.close()

    # --- dev-mode helpers -------------------------------------------------

    def _emit_http(
        self,
        method: str,
        path: str,
        body: RequestBody | None,
        response: httpx.Response,
        *,
        bytes_received: int | None,
        retry: int,
        start: float,
    ) -> None:
        """Record one answered HTTP call as a dev-mode ``http`` event.

        Both request surfaces emit through here, so the accounting is
        written once. ``bytes_received`` is the only thing they disagree
        on: a buffered response is sized by :func:`_response_bytes`,
        while a streamed download passes the byte count it wrote to
        disk, since a streamed response has no ``content`` to measure
        and reading it would defeat the streaming.

        Args:
            method: HTTP method of the request.
            path: Request path, which is the event's name.
            body: The JSON request body, or ``None``.
            response: The response, read for its status and its request's
                size.
            bytes_received: Size of the response body, or ``None`` when
                it could not be determined.
            retry: The attempt that produced this response.
            start: ``time.monotonic()`` when the attempt began.
        """
        cfg = self._dev_config
        if cfg is None or not cfg.enabled:
            return

        duration_ms = (time.monotonic() - start) * 1000.0
        bytes_sent = (
            len(response.request.content or b"")
            if response.request
            else _estimate_bytes(body)
        )
        metadata: dict[str, object] = {}

        if body_is_sensitive(body):
            metadata["redacted"] = "participant"

        cfg.emit(
            Event(
                timestamp=datetime.now(timezone.utc),
                kind="http",
                name=path,
                duration_ms=duration_ms,
                bytes_sent=bytes_sent,
                bytes_received=bytes_received,
                status=response.status_code,
                retry=retry,
                error=None,
                metadata=metadata,
            )
        )

    def _emit_error(
        self,
        method: str,
        path: str,
        attempt: int,
        start: float,
        error_name: str,
    ) -> None:
        cfg = self._dev_config
        if cfg is None or not cfg.enabled:
            return

        duration_ms = (time.monotonic() - start) * 1000.0
        cfg.emit(
            Event(
                timestamp=datetime.now(timezone.utc),
                kind="error",
                name=path,
                duration_ms=duration_ms,
                bytes_sent=None,
                bytes_received=None,
                status=None,
                retry=attempt,
                error=error_name,
                metadata={"method": method},
            )
        )


def _status_error(status: int, body: str, response: httpx.Response) -> TransportError:
    """Map any 4xx or 5xx status to its transport exception, without raising.

    The one status-to-exception mapper in this module.  Both request
    surfaces go through it, so the buffered path and the streaming path
    cannot drift apart on which class, message or ``Retry-After`` value a
    status produces.  Returning rather than raising is what lets the
    streaming path emit its dev-mode events around the failure before the
    exception leaves the generator.

    Precedence, highest first:

    * 401 and 403 are decided by status before the body is consulted, so
      every refusal lands in the authentication / authorization family
      whether or not the server sent a structured payload.  A
      ``consent_denied`` payload still refines the class, through
      :func:`_refusal_transport_error`.
    * A structured payload on any other status, which is how a 502
      becomes :class:`TransportConsentLookupError` and a 409 becomes
      :class:`TransportResultNotReadyError`.  ``result_not_ready`` is
      honoured on a 409 only, so the same payload under any other status
      falls through to the rules below.
    * 404, then 429 with its ``Retry-After`` header.
    * Any other 4xx is a validation failure.
    * Anything left, meaning 5xx, is a server error. A 503 carrying
      ``service_unavailable`` or ``backend_not_configured`` becomes the
      matching :class:`TransportServerError` subclass, through
      :func:`_server_transport_error`.

    Args:
        status: The response status code.
        body: The response body as text.
        response: The response itself, read only for its headers.

    Returns:
        The transport exception for this status, ready to raise.
    """
    if status in (401, 403):
        return _refusal_transport_error(status, body)
    structured_error = _structured_transport_error(status, body)
    if structured_error is not None:
        return structured_error
    if status == 404:
        return TransportNotFoundError(status, body)
    if status == 429:
        return TransportRateLimitError(
            status, body, retry_after=_parse_retry_after(response)
        )
    if 400 <= status < 500:
        return TransportValidationError(status, body)
    return _server_transport_error(status, body)


def _server_transport_error(status: int, body: str) -> TransportServerError:
    """Build the transport error for a 5xx, refined by its ``errorType``.

    Two error types are recognised, each on a 503 only, the one status
    the server sends them with: ``service_unavailable``, another request
    for the same query still holding its lock, and
    ``backend_not_configured``, a deployment with no HPDS backend for
    the route. Both stay :class:`TransportServerError` subclasses, so a
    caller that does not tell them apart sees the 5xx it always did.
    Any other 5xx, and a 503 whose body carries neither type, is a plain
    :class:`TransportServerError`.

    Args:
        status: The response status code, 500 or above.
        body: The response body as text.

    Returns:
        The transport exception for this status, ready to raise.
    """
    if status == 503:
        error_type = _body_error_type(body)
        if error_type == "service_unavailable":
            return TransportServiceBusyError(status, body)
        if error_type == "backend_not_configured":
            return TransportBackendNotConfiguredError(status, body)
    return TransportServerError(status, body)


def _body_error_type(body: str) -> str | None:
    """Return the string ``errorType`` of a JSON object body, if it has one."""
    try:
        payload = json.loads(body)
    except (ValueError, RecursionError):
        return None
    if not isinstance(payload, dict):
        return None
    error_type = payload.get("errorType")
    return error_type if isinstance(error_type, str) else None


def _raise_for_status(status: int, body: str, response: httpx.Response) -> None:
    """Raise the exception :func:`_status_error` maps a 4xx to.

    The buffered path's wrapper, so :meth:`PicSureClient._request` can
    keep its 4xx handling as a ``try`` / ``except TransportError`` block
    that tags the failure as already emitted.  It adds no mapping of its
    own.

    ``_request`` calls this for 4xx only and keeps its own 5xx branch,
    because the two have different retry policies: a 5xx on a GET is
    re-sent once unless the caller opted out, while the streaming path
    re-sends nothing on a 5xx, whatever the method.  A 4xx is
    never retried on either path, which is why this half can be shared.
    That branch calls :func:`_status_error` directly and reads the retry
    decision off the exception it returns, so the mapping itself still
    lives in one place.
    """
    raise _status_error(status, body, response)


def _is_resendable_server_error(
    error: TransportError, *, resend_after_send: bool
) -> bool:
    """Whether a 5xx that mapped to ``error`` may be sent again.

    A structured consent failure is the server reporting a decision it
    could not reach, not an outage, and it maps to a class of its own
    rather than to :class:`TransportServerError`; re-sending it changes
    nothing, so it never is.  Nor is a 503 carrying
    ``backend_not_configured``, a configuration problem that the same
    request meets again.  Any other 5xx is re-sent only when
    ``resend_after_send`` allows it, which is a GET that has not opted
    out, because a POST the server already saw may have partially
    executed.

    Args:
        error: What :func:`_status_error` mapped the response to.
        resend_after_send: Whether a request the server already received
            may be sent again.

    Returns:
        ``True`` when another attempt is safe and worth making.
    """
    return (
        isinstance(error, TransportServerError)
        and not isinstance(error, TransportBackendNotConfiguredError)
        and resend_after_send
    )


def _refusal_transport_error(status: int, body: str) -> TransportError:
    """Build the transport error for a 401 or 403.

    A ``consent_denied`` payload refines the refusal into
    :class:`TransportConsentDeniedError`, which keeps the server's own
    ``errorType`` and message.  Every other 401 / 403 becomes a plain
    :class:`TransportAuthenticationError`, including one carrying
    ``consent_lookup_failed``, which the backend only ever emits as a
    502, so callers can rely on the status alone to place it.
    """
    structured_error = _structured_transport_error(status, body)
    if isinstance(structured_error, TransportConsentDeniedError):
        return structured_error
    return TransportAuthenticationError(status, body)


def _structured_transport_error(
    status: int, body: str
) -> (
    TransportConsentDeniedError
    | TransportConsentLookupError
    | TransportResultNotReadyError
    | None
):
    """Return the typed error encoded in an HTTP error body, if any.

    Three ``errorType`` values are recognised: ``consent_denied``,
    ``consent_lookup_failed`` and ``result_not_ready``. The last one is
    recognised only on a 409, the one status the server sends it with, so
    a 400 or a 5xx that happens to carry it is not read as a result the
    caller should wait for. Any other value, and a body that is not a
    JSON object carrying a string ``errorType`` and a string ``message``,
    yields ``None`` so the status decides.
    """
    try:
        payload = json.loads(body)
    except json.JSONDecodeError:
        return None
    if not isinstance(payload, dict):
        return None
    error_type = payload.get("errorType")
    server_message = payload.get("message")
    if not isinstance(error_type, str) or not isinstance(server_message, str):
        return None
    if error_type == "consent_denied":
        return TransportConsentDeniedError(status, body, error_type, server_message)
    if error_type == "consent_lookup_failed":
        return TransportConsentLookupError(status, body, error_type, server_message)
    if error_type == "result_not_ready" and status == 409:
        return TransportResultNotReadyError(status, body, error_type, server_message)
    return None


def _parse_retry_after(response: httpx.Response) -> int | None:
    """Parse a ``Retry-After`` header as an integer number of seconds.

    Returns ``None`` for missing headers and for HTTP-date values that
    cannot be parsed as a plain integer.  We intentionally don't try to
    parse HTTP-date here: the value we want to surface is "seconds from
    now," and converting a date to that requires a wall-clock reference
    the caller can compute themselves if needed.
    """
    raw = response.headers.get("Retry-After")
    if raw is None:
        return None
    try:
        return int(raw.strip())
    except (TypeError, ValueError):
        return None


class _TimeoutKwargs(TypedDict, total=False):
    """The request kwargs :func:`_timeout_kwargs` may produce."""

    timeout: float


def _timeout_kwargs(timeout: float | None) -> _TimeoutKwargs:
    """Render a per-request timeout override as request kwargs.

    Absent an override the key is omitted entirely, so the request keeps
    the client-wide timeout rather than passing ``None``, which httpx
    reads as "no deadline at all".
    """
    return {} if timeout is None else {"timeout": timeout}


def _remove_partial(part_path: Path) -> None:
    """Best-effort removal of a staging file after a failed download.

    If the partial cannot be deleted there is nothing useful to do; the
    original failure is the one worth propagating.
    """
    with contextlib.suppress(OSError):
        part_path.unlink(missing_ok=True)


def _response_bytes(response: httpx.Response) -> int | None:
    """Size a response body, or ``None`` when it has not been read.

    A streamed response raises ``httpx.ResponseNotRead`` rather than
    answering, and reading it to answer would defeat the streaming. The
    streaming path's error branch reaches this state too, when reading
    the small error body itself failed.
    """
    try:
        return len(response.content or b"")
    except httpx.ResponseNotRead:
        return None


def _estimate_bytes(body: RequestBody | None) -> int | None:
    if body is None:
        return 0
    import json as _json

    try:
        return len(_json.dumps(body).encode("utf-8"))
    except (TypeError, ValueError):
        return None
