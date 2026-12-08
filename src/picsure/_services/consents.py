from __future__ import annotations

from picsure._services._errors import translate_transport_error
from picsure._transport.client import PicSureClient, json_object
from picsure._transport.errors import TransportError
from picsure.errors import PicSureConnectionError, PicSureQueryError

_CONSENTS_PATH = "/psama/user/me/consents"
_CONSENTS_OPERATION = "the PSAMA consent lookup"


def fetch_consents(client: PicSureClient) -> list[str]:
    """Fetch the user's consent list from PSAMA.

    The response's ``consents`` field lists the study-consent
    identifiers the user is authorized for, which is what dictionary-api
    calls require on authorized deployments.

    An empty list here means "no authorized studies", not a failure.

    Args:
        client: Authenticated HTTP client.

    Returns:
        The list of consent identifiers (e.g. ``["phs000007.c1", ...]``).
        Empty list if the ``consents`` field is missing or null.

    Raises:
        PicSureAuthenticationError: If the token is rejected (HTTP 401).
        PicSureAuthorizationError: If the account may not read its own
            consents (HTTP 403).
        PicSureConnectionError: If PSAMA could not be reached or failed,
            and if the response body could not be read as the
            consents object, which on this route points at the
            base URL rather than at the response. That covers a body that
            is not JSON and a body that is JSON but not an object, a
            top-level array for instance. Narrowing inside the ``try``
            changed the second case, which used to raise
            :class:`~picsure.errors.PicSureQueryError`. The two classes
            are siblings under ``PicSureError`` and neither catches the
            other, and ``connect()`` calls this function unguarded on a
            consent-gated platform, so an ``except PicSureQueryError``
            around ``picsure.connect(...)`` no longer catches an array
            here. Also if ``consents`` is neither a list nor null, such
            as the map of consent groups PSAMA sent before the
            harmonization release.
    """
    try:
        response = json_object(client.get_json(_CONSENTS_PATH), path=_CONSENTS_PATH)
    except TransportError as exc:
        raise translate_transport_error(exc, operation=_CONSENTS_OPERATION) from exc
    except PicSureQueryError as exc:
        raise PicSureConnectionError(
            f"{_CONSENTS_PATH} answered with a body the consent list could not "
            f"be read from: either it is not JSON at all, or it is JSON that "
            f"is not the consents object this route returns. This usually "
            f"means the URL is not a PIC-SURE deployment root. The decoder "
            f"said: {exc}"
        ) from exc

    consents = response.get("consents")
    if consents is None:
        return []
    if not isinstance(consents, list):
        raise PicSureConnectionError(
            f"{_CONSENTS_PATH} answered with consents that are not a list. "
            f"This adapter reads the flat consent list PSAMA serves from the "
            f"harmonization release on; an older PSAMA sends a map of consent "
            f"groups instead, which it no longer reads."
        )
    return [str(c) for c in consents]
