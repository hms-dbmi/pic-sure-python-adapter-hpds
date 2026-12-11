"""Internal transport-layer exception hierarchy.

Every class here that carries a server response body redacts it on the
way in, through :func:`redact_credentials`. A service re-raises the
public error with ``raise translate_transport_error(...) from exc``, and
Python renders the whole cause chain, so an unredacted transport message
would print a server-echoed token one frame above the redacted public
one. Redacting at construction keeps both the message and the stored
``body`` clean wherever the exception is rendered.

This hierarchy is not parallel to the public one in
:mod:`picsure.errors`, so a transport-level ``except`` written by
analogy with a public one catches a different set of failures.
:class:`_TransportStructuredError` names the two classes whose parent
differs. One more divergence sits at the top: a 401 and a 403 both
become :class:`TransportAuthenticationError` here, and the public side
splits them into ``PicSureAuthenticationError`` and
``PicSureAuthorizationError`` by re-reading ``status_code``.
"""

from __future__ import annotations

import re

_CREDENTIAL_PATTERNS = (
    re.compile(
        r"(?i)\bbearer\s+(?=[A-Za-z0-9._~+/=-]{8,})"
        r"[A-Za-z0-9._~+/=-]*[0-9._~+/=-][A-Za-z0-9._~+/=-]*"
    ),
    re.compile(r"[A-Za-z0-9_-]{10,}\.[A-Za-z0-9_-]{10,}\.[A-Za-z0-9_-]{6,}"),
)
_REDACTED = "<redacted token>"


def redact_credentials(text: str) -> str:
    """Replace anything shaped like a credential in server-supplied text.

    A PIC-SURE response can echo the request's bearer token back in an
    error body. Keeping that body on an exception, or quoting it into a
    message, would put the token into every traceback and log line that
    renders the exception. Two shapes are replaced: a ``Bearer <value>``
    header fragment and a JWT (three base64url segments).

    The header fragment is replaced first, so ``"Bearer <jwt>"`` leaves
    one placeholder rather than the two a leading JWT pass produces: the
    header pattern would otherwise swallow the leading half of the
    placeholder the JWT pass had just written. The placeholder it leaves
    behind carries no dot, so the JWT pattern cannot match it in turn.

    What the header pattern matches after "bearer" is bounded three
    ways: to base64url and JWT characters, to at least eight of them,
    and to a run in which at least one character is not a letter. The
    character bound keeps the match off the rest of a compact JSON error
    body, whose commas carry no space, so the status and the path
    survive next to the redaction. The non-letter bound is what tells a
    credential from a word: a base64url value or a JWT carries a digit
    or one of ``. _ ~ + / = -``, and an ordinary English word carries
    neither, so "the bearer authentication scheme" is left intact. A
    bearer value made only of letters is therefore not redacted, which
    no PIC-SURE token is, every one of them being a JWT.

    Public rather than underscored because
    :mod:`picsure._services._errors` applies it a second time on the way
    into a user-facing message, and a name that says "private to this
    module" crossing a package boundary reads as a mistake rather than
    as the deliberate second pass it is.

    Args:
        text: Server-supplied text, typically a response body.

    Returns:
        The same text with every credential-shaped run replaced by
        ``<redacted token>``.
    """
    for pattern in _CREDENTIAL_PATTERNS:
        text = pattern.sub(_REDACTED, text)
    return text


class TransportError(Exception):
    """Base class for internal transport-layer errors."""


class TransportAuthenticationError(TransportError):
    """HTTP 401 or 403 from the server.

    The stored ``body`` is redacted, because a refusal is the response
    most likely to echo the credential that was refused.
    """

    def __init__(self, status_code: int, body: str) -> None:
        self.status_code = status_code
        self.body = redact_credentials(body)
        super().__init__(f"HTTP {status_code}: {self.body[:200]}")


class TransportServerError(TransportError):
    """HTTP 5xx from the server after retries.

    The stored ``body`` is redacted.
    """

    def __init__(self, status_code: int, body: str) -> None:
        self.status_code = status_code
        self.body = redact_credentials(body)
        super().__init__(f"HTTP {status_code}: {self.body[:200]}")


class TransportServiceBusyError(TransportServerError):
    """HTTP 503 carrying ``errorType: service_unavailable``.

    The server sends this when another request for the same query is
    still in progress and holds the query's lock. The busy request has
    a run or a download in flight, so the job flow waits and sends the
    download again rather than failing. Everywhere else it is the
    :class:`TransportServerError` it subclasses, and translates and
    resends the same way.
    """


class TransportBackendNotConfiguredError(TransportServerError):
    """HTTP 503 carrying ``errorType: backend_not_configured``.

    The deployment has no HPDS backend configured for the route that
    was called. That is a server configuration problem that does not
    clear on its own, so nothing resends or polls through it, and the
    translator names it as a configuration error rather than as a
    temporary outage.
    """


class _TransportStructuredError(TransportError):
    """Base class for server responses with a documented error payload.

    The stored ``body`` and ``server_message`` are both redacted.

    This is where the two error trees stop being parallel. Every
    subclass hangs here, directly under :class:`TransportError`, while
    the public counterpart of each consent class hangs under the class
    for its status:

    * :class:`TransportConsentLookupError` is a sibling of
      :class:`TransportServerError`, so ``except TransportServerError``
      does not catch the 502 consent-lookup case. Its public
      counterpart ``PicSureConsentLookupError`` is a child of
      ``PicSureServerError``, so ``except PicSureServerError`` does
      catch that one.
    * :class:`TransportConsentDeniedError` is not a
      :class:`TransportAuthenticationError`, while its public
      counterpart ``PicSureConsentDeniedError`` is a
      ``PicSureAuthError``.

    A transport-level ``except`` or ``isinstance`` therefore must not be
    written by analogy with the public tree.
    ``_services/query_run.py``'s ``_raise_query_error`` branches on
    ``isinstance(exc, TransportServerError)`` to reword a 5xx on a
    variant result type. A 502 carrying ``consent_lookup_failed`` does
    not match that branch and reaches the public hierarchy through
    ``translate_transport_error``, which tests for both classes here
    before it tests for :class:`TransportServerError`.
    """

    def __init__(
        self,
        status_code: int,
        body: str,
        error_type: str,
        server_message: str,
    ) -> None:
        self.status_code = status_code
        self.body = redact_credentials(body)
        self.error_type = error_type
        self.server_message = redact_credentials(server_message)
        super().__init__(f"HTTP {status_code} {error_type}: {self.server_message}")


class TransportConsentDeniedError(_TransportStructuredError):
    """The request was denied because the caller no longer has consent."""


class TransportConsentLookupError(_TransportStructuredError):
    """The server could not resolve the caller's consent permissions."""


class TransportResultNotReadyError(_TransportStructuredError):
    """The result of a query job cannot be downloaded yet.

    The server answers the result route with a 409 carrying
    ``result_not_ready`` when the job is still queued or running, when
    the result was lost to a server restart, and when it is being run
    again after the caller's access changed. In every case the server
    has a run in flight, so the caller goes back to polling status
    rather than failing. It is not a
    :class:`TransportValidationError`, which is what any other 409
    becomes, and it has no public counterpart of its own: one that
    outlives the wait is translated to ``PicSureConnectionError``.
    """


class TransportConnectionError(TransportError):
    """Network-level failure: DNS, timeout, connection refused."""


class TransportTLSError(TransportConnectionError):
    """TLS certificate verification failed before the request was sent.

    Carries the fully-rendered, user-facing explanation: the host, the
    reason OpenSSL gave, and how to trust the certificate.  Retrying is
    pointless, so the client never re-sends after one of these.
    """


class TransportValidationError(TransportError):
    """HTTP 400 / 422 / other 4xx from the server.

    The server rejected the request as malformed or otherwise invalid.
    Callers should surface this as a user-facing validation error. The
    stored ``body`` is redacted.
    """

    def __init__(self, status_code: int, body: str) -> None:
        self.status_code = status_code
        self.body = redact_credentials(body)
        super().__init__(f"HTTP {status_code}: {self.body[:200]}")


class TransportNotFoundError(TransportError):
    """HTTP 404 from the server.

    The requested path or resource does not exist on the server. The
    stored ``body`` is redacted.
    """

    def __init__(self, status_code: int, body: str) -> None:
        self.status_code = status_code
        self.body = redact_credentials(body)
        super().__init__(f"HTTP {status_code}: {self.body[:200]}")


class TransportRateLimitError(TransportError):
    """HTTP 429 from the server.

    The server throttled the request.  ``retry_after`` captures the
    ``Retry-After`` header value when it is an integer number of
    seconds; HTTP-date values and missing headers leave it ``None``.
    The stored ``body`` is redacted.
    """

    def __init__(
        self, status_code: int, body: str, retry_after: int | None = None
    ) -> None:
        self.status_code = status_code
        self.body = redact_credentials(body)
        self.retry_after = retry_after
        suffix = f" (retry after {retry_after}s)" if retry_after is not None else ""
        super().__init__(f"HTTP {status_code}{suffix}: {self.body[:200]}")
