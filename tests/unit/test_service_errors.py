"""Message-level tests for the shared transport-to-public translator.

The strings asserted here are the product surface: they are what a
researcher reads when a call fails, so they are pinned exactly rather
than matched loosely.
"""

import json
import traceback

import pytest

from picsure._services._errors import (
    rate_limit_message,
    translate_transport_error,
)
from picsure._transport.errors import (
    TransportAuthenticationError,
    TransportBackendNotConfiguredError,
    TransportConnectionError,
    TransportConsentDeniedError,
    TransportConsentLookupError,
    TransportNotFoundError,
    TransportRateLimitError,
    TransportResultNotReadyError,
    TransportServerError,
    TransportServiceBusyError,
    TransportTLSError,
    TransportValidationError,
)
from picsure.errors import (
    PicSureAuthenticationError,
    PicSureAuthError,
    PicSureAuthorizationError,
    PicSureConnectionError,
    PicSureConsentDeniedError,
    PicSureConsentLookupError,
    PicSureError,
    PicSureQueryError,
    PicSureServerError,
    PicSureTLSError,
    PicSureValidationError,
)

OPERATION = "the dictionary search"


class TestUnauthenticated:
    """401: the token itself is the problem."""

    def test_401_raises_authentication_error(self):
        result = translate_transport_error(
            TransportAuthenticationError(401, "Token is invalid or expired"),
            operation=OPERATION,
        )
        assert type(result) is PicSureAuthenticationError

    def test_401_message_names_the_token_and_says_how_to_fix_it(self):
        result = translate_transport_error(
            TransportAuthenticationError(401, "Token is invalid or expired"),
            operation=OPERATION,
        )
        assert str(result) == (
            "Your PIC-SURE token was rejected on the dictionary search (HTTP 401). "
            "The token is missing, malformed, or expired. This is not a "
            "permissions problem and not a server outage. Copy a fresh token from "
            "the PIC-SURE user interface and pass it as picsure.connect(token=...)."
            " The server said: Token is invalid or expired"
        )

    def test_401_keeps_its_wording_whatever_reason_the_body_gives(self):
        result = translate_transport_error(
            TransportAuthenticationError(
                401,
                _error_body(
                    "unauthorized",
                    "Cannot find matched long term token, your token might have "
                    "been refreshed.",
                ),
            ),
            operation=OPERATION,
        )
        assert type(result) is PicSureAuthenticationError
        assert str(result) == (
            "Your PIC-SURE token was rejected on the dictionary search (HTTP 401, "
            "unauthorized). The token is missing, malformed, or expired. This is "
            "not a permissions problem and not a server outage. Copy a fresh token "
            "from the PIC-SURE user interface and pass it as "
            "picsure.connect(token=...). The server said: Cannot find matched long "
            "term token, your token might have been refreshed."
        )

    def test_401_message_does_not_blame_availability(self):
        result = translate_transport_error(
            TransportAuthenticationError(401, "unauthorized"),
            operation=OPERATION,
        )
        assert "unavailable" not in str(result)
        assert "could not reach" not in str(result).lower()

    def test_401_truncates_a_long_server_body(self):
        result = translate_transport_error(
            TransportAuthenticationError(401, "x" * 500),
            operation=OPERATION,
        )
        assert str(result).endswith("The server said: " + "x" * 200)

    def test_401_with_an_empty_body_omits_the_server_quote(self):
        result = translate_transport_error(
            TransportAuthenticationError(401, ""), operation=OPERATION
        )
        assert "The server said" not in str(result)


class TestUnauthorized:
    """403: the server's reason picks the explanation."""

    def test_403_raises_authorization_error(self):
        result = translate_transport_error(
            TransportAuthenticationError(403, "Forbidden"),
            operation=OPERATION,
        )
        assert type(result) is PicSureAuthorizationError

    def test_403_without_a_recognised_reason_says_the_account_lacks_access(self):
        result = translate_transport_error(
            TransportAuthenticationError(403, "Forbidden"),
            operation=OPERATION,
        )
        assert str(result) == (
            "PIC-SURE refused the dictionary search (HTTP 403). Your account does "
            "not have access to this request. The server said: Forbidden"
        )

    def test_403_access_rule_denial_says_the_account_lacks_access(self):
        result = translate_transport_error(
            TransportAuthenticationError(
                403, _error_body("forbidden", "User doesn't have enough privileges.")
            ),
            operation=OPERATION,
        )
        assert type(result) is PicSureAuthorizationError
        assert str(result) == (
            "PIC-SURE refused the dictionary search (HTTP 403, forbidden). Your "
            "account does not have access to this request. The server said: "
            "User doesn't have enough privileges."
        )

    def test_403_on_another_users_query_names_the_owner(self):
        result = translate_transport_error(
            TransportAuthenticationError(
                403,
                _error_body(
                    "forbidden", "Only the user who submitted this query can read it"
                ),
            ),
            operation=OPERATION,
        )
        assert type(result) is PicSureAuthorizationError
        assert str(result) == (
            "PIC-SURE refused the dictionary search (HTTP 403, forbidden). This "
            "query was submitted by another user; only its owner can read it. The "
            "server said: Only the user who submitted this query can read it"
        )

    def test_403_on_a_stale_long_term_token_asks_for_a_fresh_token(self):
        result = translate_transport_error(
            TransportAuthenticationError(
                403,
                _error_body(
                    "forbidden",
                    "Cannot find matched long term token, your token might have "
                    "been refreshed.",
                ),
            ),
            operation=OPERATION,
        )
        assert type(result) is PicSureAuthorizationError
        assert str(result) == (
            "PIC-SURE refused the dictionary search (HTTP 403, forbidden). Your "
            "token is no longer valid. Copy a fresh token from the PIC-SURE user "
            "interface and pass it as picsure.connect(token=...). The server said: "
            "Cannot find matched long term token, your token might have been "
            "refreshed."
        )

    @pytest.mark.parametrize(
        ("error_type", "message"),
        [
            pytest.param(
                "bad_request",
                "Only the user who submitted this query can read it",
                id="owner-message-under-another-error-type",
            ),
            pytest.param(
                None,
                "Cannot find matched long term token, your token might have "
                "been refreshed.",
                id="stale-token-message-without-an-error-type",
            ),
            pytest.param(
                "forbidden",
                "Access denied: only the user who submitted this query can read it",
                id="owner-wording-not-at-the-start",
            ),
        ],
    )
    def test_403_reason_that_does_not_match_exactly_falls_back_to_access_denied(
        self, error_type, message
    ):
        result = translate_transport_error(
            TransportAuthenticationError(403, _error_body(error_type, message)),
            operation=OPERATION,
        )
        assert "Your account does not have access to this request." in str(result)
        assert "only its owner" not in str(result)
        assert "no longer valid" not in str(result)

    def test_403_message_does_not_blame_availability(self):
        result = translate_transport_error(
            TransportAuthenticationError(403, "Forbidden"),
            operation=OPERATION,
        )
        assert "unavailable" not in str(result)

    def test_403_does_not_promise_the_token_is_valid(self):
        """PSAMA answers 403 for a stale token on /user/me/consents."""
        result = translate_transport_error(
            TransportAuthenticationError(403, "Forbidden"),
            operation=OPERATION,
        )
        assert "token is valid" not in str(result)

    def test_403_with_an_empty_body_omits_the_server_quote(self):
        result = translate_transport_error(
            TransportAuthenticationError(403, ""), operation=OPERATION
        )
        assert "The server said" not in str(result)
        assert str(result).endswith("does not have access to this request.")


class TestConsentDenied:
    """403 + errorType consent_denied: a refinement of "not permitted"."""

    def _translate(self):
        return translate_transport_error(
            TransportConsentDeniedError(
                403,
                '{"errorType":"consent_denied","message":"Consent does not permit '
                'this query"}',
                "consent_denied",
                "Consent does not permit this query",
            ),
            operation=OPERATION,
        )

    def test_raises_consent_denied_error(self):
        assert type(self._translate()) is PicSureConsentDeniedError

    def test_message_separates_consent_from_token_validity(self):
        assert str(self._translate()) == (
            "Consent denied for the dictionary search (HTTP 403). This is a "
            "consent decision, not an outage: your approved consents do not cover "
            "the data this request touches. The server said: Consent does not "
            "permit this query"
        )

    def test_carries_the_server_payload(self):
        result = self._translate()
        assert result.status_code == 403
        assert result.error_type == "consent_denied"
        assert result.server_message == "Consent does not permit this query"


class TestConsentLookupFailed:
    """502 + errorType consent_lookup_failed: a server-side fault."""

    def _translate(self):
        return translate_transport_error(
            TransportConsentLookupError(
                502,
                '{"errorType":"consent_lookup_failed","message":"Unable to verify '
                "the caller's consents\"}",
                "consent_lookup_failed",
                "Unable to verify the caller's consents",
            ),
            operation=OPERATION,
        )

    def test_raises_consent_lookup_error(self):
        assert type(self._translate()) is PicSureConsentLookupError

    def test_message_blames_neither_the_token_nor_the_approvals(self):
        assert str(self._translate()) == (
            "The server could not resolve your consent permissions for the "
            "dictionary search (HTTP 502). This is a failure inside PIC-SURE, not "
            "a problem with your token or your approvals; try again shortly. The "
            "server said: Unable to verify the caller's consents"
        )

    def test_carries_the_server_payload(self):
        result = self._translate()
        assert result.status_code == 502
        assert result.error_type == "consent_lookup_failed"


class TestUnreachableServer:
    """Nothing came back: the third cause."""

    def test_connection_failure_raises_connection_error(self):
        result = translate_transport_error(
            TransportConnectionError("Connection refused"),
            operation=OPERATION,
        )
        assert type(result) is PicSureConnectionError
        assert str(result) == (
            "Could not reach the PIC-SURE server for the dictionary search. The "
            "server may be temporarily unavailable, or the network path to it is "
            "down. Details: Connection refused"
        )

    def test_certificate_failure_raises_tls_error_verbatim(self):
        message = (
            "TLS certificate verification failed for nhanes-dev.hms.harvard.edu: "
            "[SSL: CERTIFICATE_VERIFY_FAILED] certificate verify failed. Pass "
            "verify=False or set PICSURE_SSL_VERIFY."
        )
        result = translate_transport_error(
            TransportTLSError(message), operation=OPERATION
        )
        assert type(result) is PicSureTLSError
        assert str(result) == message

    def test_5xx_raises_server_error(self):
        result = translate_transport_error(
            TransportServerError(500, "Internal Server Error"),
            operation=OPERATION,
        )
        assert type(result) is PicSureServerError
        assert str(result) == (
            "The server failed to complete the dictionary search (HTTP 500) and "
            "may be temporarily unavailable. Try again shortly. The server said: "
            "Internal Server Error"
        )

    def test_503_backend_not_configured_names_a_configuration_error(self):
        result = translate_transport_error(
            TransportBackendNotConfiguredError(
                503,
                _error_body(
                    "backend_not_configured",
                    "HPDS backend 'open' is not configured in this deployment",
                ),
            ),
            operation=OPERATION,
        )
        assert type(result) is PicSureServerError
        assert str(result) == (
            "The PIC-SURE server is not configured to run the dictionary search "
            "(HTTP 503, backend_not_configured). This is a server configuration "
            "error, not a temporary outage, so trying again will not help; report "
            "it to the administrators of this PIC-SURE deployment. The server "
            "said: HPDS backend 'open' is not configured in this deployment"
        )

    def test_503_service_unavailable_says_another_request_is_running(self):
        result = translate_transport_error(
            TransportServiceBusyError(
                503,
                _error_body(
                    "service_unavailable",
                    "Another request for this query is still in progress. Try "
                    "again shortly.",
                ),
            ),
            operation=OPERATION,
        )
        assert type(result) is PicSureServerError
        assert str(result) == (
            "The server was still busy with another request for the dictionary "
            "search (HTTP 503, service_unavailable). Try again shortly. The server "
            "said: Another request for this query is still in progress. Try again "
            "shortly."
        )


class TestRemainingStatuses:
    def test_400_raises_validation_error(self):
        result = translate_transport_error(
            TransportValidationError(400, "Bad Request"), operation=OPERATION
        )
        assert type(result) is PicSureValidationError
        assert str(result) == (
            "The server rejected the dictionary search (HTTP 400). The server "
            "said: Bad Request"
        )

    def test_404_raises_query_error(self):
        result = translate_transport_error(
            TransportNotFoundError(404, "no such route"), operation=OPERATION
        )
        assert type(result) is PicSureQueryError
        assert str(result) == (
            "The endpoint for the dictionary search returned HTTP 404. The server "
            "said: no such route"
        )

    def test_429_names_the_operation_and_the_retry_delay(self):
        result = translate_transport_error(
            TransportRateLimitError(429, "slow down", retry_after=30),
            operation=OPERATION,
        )
        assert type(result) is PicSureConnectionError
        assert str(result) == (
            "Rate limited on the dictionary search; server said retry after 30 seconds."
        )

    def test_429_without_retry_after_still_advises_waiting(self):
        result = translate_transport_error(
            TransportRateLimitError(429, "slow down"), operation=OPERATION
        )
        assert str(result) == (
            "Rate limited on the dictionary search. Please wait and try again."
        )

    def test_result_not_ready_raises_connection_error(self):
        result = translate_transport_error(
            TransportResultNotReadyError(
                409, "{}", "result_not_ready", "The result is being prepared again"
            ),
            operation=OPERATION,
        )
        assert type(result) is PicSureConnectionError
        assert str(result) == (
            "The server did not have a result ready for the dictionary search "
            "(HTTP 409). It is still being prepared, or is being run again after "
            "a server restart or a change to your access. Try again shortly. The "
            "server said: The result is being prepared again"
        )

    def test_unclassified_transport_error_falls_back_to_connection_error(self):
        from picsure._transport.errors import TransportError

        result = translate_transport_error(
            TransportError("something odd"), operation=OPERATION
        )
        assert type(result) is PicSureConnectionError


class TestRateLimitMessage:
    def test_suffix_is_appended_after_rate_limited(self):
        assert rate_limit_message(
            TransportRateLimitError(429, "", retry_after=5), suffix=" on the query"
        ) == ("Rate limited on the query; server said retry after 5 seconds.")

    def test_bare_message_when_no_suffix_and_no_retry_after(self):
        assert rate_limit_message(TransportRateLimitError(429, "")) == (
            "Rate limited. Please wait and try again."
        )


class TestGrammar:
    """The templates must read as sentences for every operation phrase."""

    OPERATIONS = [
        "the dictionary search",
        "the dictionary facets lookup",
        "the PSAMA consent lookup",
        "the query",
        "the saved-query load",
        "the genomic value lookup",
        "the PFB export download",
        "the saveQueryByName query submit",
    ]

    @pytest.mark.parametrize("operation", OPERATIONS)
    def test_operation_is_named_and_never_trails_a_bare_verb(self, operation):
        """The old template produced "Could not fetch consents PSAMA."."""
        errors = [
            TransportAuthenticationError(401, "body"),
            TransportAuthenticationError(403, "body"),
            TransportValidationError(400, "body"),
            TransportNotFoundError(404, "body"),
            TransportServerError(500, "body"),
            TransportConnectionError("refused"),
        ]
        for exc in errors:
            message = str(translate_transport_error(exc, operation=operation))
            assert operation in message
            assert "  " not in message
            assert (
                message.split(operation)[0]
                .rstrip()
                .endswith(("on", "for", "rejected", "refused", "complete"))
            )


class TestNoTokenLeakage:
    """A token must never reach a message, even if the server echoes one."""

    def test_translator_adds_nothing_but_the_server_body(self):
        token = "eyJhbGciOiJIUzI1NiJ9.super-secret-payload.signature"
        for exc in (
            TransportAuthenticationError(401, "rejected"),
            TransportAuthenticationError(403, "forbidden"),
            TransportServerError(500, "boom"),
            TransportConnectionError("refused"),
        ):
            assert token not in str(translate_transport_error(exc, operation=OPERATION))

    TOKEN = (
        "eyJhbGciOiJIUzI1NiIsInR5cCI6IkpXVCJ9.eyJzdWIiOiJsZWFrLXByb2JlIn0"
        ".c2lnbmF0dXJlLWJ5dGVz"
    )

    @pytest.mark.parametrize(
        "exc",
        [
            TransportAuthenticationError(401, f"Token rejected: {TOKEN}"),
            TransportAuthenticationError(403, f"Forbidden for Bearer {TOKEN}"),
            TransportValidationError(400, f"bad request {TOKEN}"),
            TransportNotFoundError(404, f"no route for {TOKEN}"),
            TransportServerError(500, f"boom {TOKEN}"),
        ],
    )
    def test_a_token_echoed_in_the_body_is_redacted(self, exc):
        message = str(translate_transport_error(exc, operation=OPERATION))
        assert self.TOKEN not in message
        assert "<redacted token>" in message

    @pytest.mark.parametrize(
        "exc",
        [
            TransportConsentDeniedError(
                403, "{}", "consent_denied", f"denied for {TOKEN}"
            ),
            TransportConsentLookupError(
                502, "{}", "consent_lookup_failed", f"lookup failed Bearer {TOKEN}"
            ),
        ],
    )
    def test_a_token_echoed_in_server_message_is_redacted(self, exc):
        message = str(translate_transport_error(exc, operation=OPERATION))
        assert self.TOKEN not in message
        assert "<redacted token>" in message

    def test_ordinary_server_text_is_quoted_unchanged(self):
        message = str(
            translate_transport_error(
                TransportValidationError(400, "Query name must be ASCII."),
                operation=OPERATION,
            )
        )
        assert "The server said: Query name must be ASCII." in message

    @pytest.mark.parametrize(
        "exc",
        [
            TransportAuthenticationError(401, f"Token rejected: Bearer {TOKEN}"),
            TransportValidationError(400, f"bad request {TOKEN}"),
            TransportNotFoundError(404, f"no route for {TOKEN}"),
            TransportRateLimitError(429, f"slow down {TOKEN}", retry_after=5),
            TransportServerError(500, f"boom {TOKEN}"),
            TransportConsentDeniedError(
                403, f'{{"m":"{TOKEN}"}}', "consent_denied", f"denied for {TOKEN}"
            ),
            TransportConsentLookupError(
                502, f'{{"m":"{TOKEN}"}}', "consent_lookup_failed", f"failed {TOKEN}"
            ),
        ],
    )
    def test_the_transport_error_itself_carries_no_token(self, exc):
        assert self.TOKEN not in str(exc)
        assert self.TOKEN not in exc.body
        assert "<redacted token>" in exc.body

    def test_a_bearer_header_fragment_leaves_exactly_one_placeholder(self):
        """The bearer pattern runs first, so it cannot eat a placeholder.

        With the JWT pattern first, "Bearer <jwt>" redacted to
        "<redacted token> token>": the bearer pattern's \\S+ swallowed the
        leading half of the placeholder the JWT pattern had just left.
        """
        exc = TransportAuthenticationError(401, f"Token rejected: Bearer {self.TOKEN}")

        assert exc.body == "Token rejected: <redacted token>"
        assert exc.body.count("<redacted token>") == 1
        assert "token>" not in exc.body.replace("<redacted token>", "")

    def test_a_compact_json_body_keeps_everything_after_the_credential(self):
        """A greedy match erases the rest of a compact JSON error body.

        Spring's default error JSON carries no space after its commas, so
        a run of non-space starting at the credential reaches the end of
        the body and takes the status and the path with it.
        """
        body = (
            f'{{"message":"Invalid token: Bearer {self.TOKEN}",'
            '"status":401,"path":"/picsure/hpds/auth/v3/query/sync"}'
        )

        exc = TransportAuthenticationError(401, body)

        assert self.TOKEN not in exc.body
        assert "<redacted token>" in exc.body
        assert '"status":401' in exc.body
        assert '"path":"/picsure/hpds/auth/v3/query/sync"' in exc.body
        assert exc.body.endswith("}")

    def test_the_english_word_bearer_is_left_alone(self):
        """The word after "bearer" is long enough to clear the length bound.

        The earlier version of this test used "of", a two-character
        word, so it passed on the length bound alone and never reached
        the question it was named for.
        """
        text = "The bearer authentication scheme failed"

        exc = TransportAuthenticationError(403, text)

        assert exc.body == text

    def test_a_short_word_after_bearer_is_left_alone(self):
        text = "The bearer of this request is not authorized"

        exc = TransportAuthenticationError(403, text)

        assert exc.body == text

    def test_a_long_all_letter_bearer_value_is_left_alone(self):
        """Only a run carrying a non-letter is credential-shaped.

        Twenty letters clear the length bound, so the non-letter
        requirement is the only thing deciding this case.
        """
        text = "Bearer abcdefghijklmnopqrst rejected"

        exc = TransportAuthenticationError(401, text)

        assert exc.body == text

    def test_two_credentials_in_one_body_are_both_redacted(self):
        exc = TransportAuthenticationError(
            401, f"first Bearer {self.TOKEN} then {self.TOKEN} end"
        )

        assert exc.body == "first <redacted token> then <redacted token> end"

    def test_a_bare_jwt_is_still_redacted(self):
        exc = TransportAuthenticationError(401, f"Token rejected: {self.TOKEN}")

        assert exc.body == "Token rejected: <redacted token>"
        assert self.TOKEN not in exc.body

    def test_a_placeholder_is_not_redacted_again(self):
        exc = TransportAuthenticationError(
            401, f"Bearer {self.TOKEN} and {self.TOKEN} both"
        )

        assert exc.body == "<redacted token> and <redacted token> both"

    def test_a_chained_traceback_carries_no_token(self):
        """The cause frame is rendered too, so it must be clean as well."""
        transport = TransportAuthenticationError(
            401, f'{{"message":"Token rejected: Bearer {self.TOKEN}"}}'
        )
        rendered = ""
        try:
            try:
                raise transport
            except TransportAuthenticationError as exc:
                raise translate_transport_error(
                    exc, operation="the connect-time credential check"
                ) from exc
        except PicSureError:
            rendered = traceback.format_exc()

        assert "<redacted token>" in rendered
        assert self.TOKEN not in rendered
        for segment in self.TOKEN.split("."):
            assert segment not in rendered


class TestTranslatorReturnsPublicErrors:
    def test_every_branch_returns_a_picsure_error(self):
        errors = [
            TransportAuthenticationError(401, "b"),
            TransportAuthenticationError(403, "b"),
            TransportConsentDeniedError(403, "b", "consent_denied", "m"),
            TransportConsentLookupError(502, "b", "consent_lookup_failed", "m"),
            TransportValidationError(400, "b"),
            TransportNotFoundError(404, "b"),
            TransportRateLimitError(429, "b"),
            TransportServerError(500, "b"),
            TransportTLSError("bad cert"),
            TransportConnectionError("refused"),
        ]
        for exc in errors:
            assert isinstance(
                translate_transport_error(exc, operation=OPERATION), PicSureError
            )

    def test_both_refusal_statuses_are_catchable_as_auth_error(self):
        for status in (401, 403):
            result = translate_transport_error(
                TransportAuthenticationError(status, "b"), operation=OPERATION
            )
            assert isinstance(result, PicSureAuthError)


_REQUEST_ID = "0b9c4d0e-6f3a-4f5e-9d55-2f0d6c1c7a11"
_WRONG_RESULT_TYPE_MESSAGE = (
    "Sample datasets are not available for the result type COUNT. They are "
    "only available for the result types DATAFRAME, DATAFRAME_PFB and "
    "DATAFRAME_TIMESERIES."
)


def _error_body(error_type: object, message: object) -> str:
    """Render the error body a PIC-SURE service answers a refusal with."""
    return json.dumps(
        {"errorType": error_type, "message": message, "requestId": _REQUEST_ID}
    )


class TestJsonRefusalBody:
    """A 4xx JSON body is quoted as its message, not as raw JSON."""

    SAVE = "the saveQueryByName query submit"

    def test_a_sample_on_an_unsupported_type_reads_as_the_server_message(self):
        result = translate_transport_error(
            TransportValidationError(
                400, _error_body("bad_request", _WRONG_RESULT_TYPE_MESSAGE)
            ),
            operation=self.SAVE,
        )
        assert type(result) is PicSureValidationError
        assert str(result) == (
            "The server rejected the saveQueryByName query submit (HTTP 400, "
            "bad_request). The server said: Sample datasets are not available "
            "for the result type COUNT. They are only available for the result "
            "types DATAFRAME, DATAFRAME_PFB and DATAFRAME_TIMESERIES."
        )

    def test_sample_disabled_reads_as_the_server_message(self):
        result = translate_transport_error(
            TransportValidationError(
                400,
                _error_body(
                    "sample_disabled",
                    "Sample datasets are not available in this PIC-SURE "
                    "environment. Remove the sample option to run the full "
                    "export.",
                ),
            ),
            operation=self.SAVE,
        )
        assert str(result) == (
            "The server rejected the saveQueryByName query submit (HTTP 400, "
            "sample_disabled). The server said: Sample datasets are not "
            "available in this PIC-SURE environment. Remove the sample option "
            "to run the full export."
        )

    def test_the_request_id_stays_out_of_the_message(self):
        result = translate_transport_error(
            TransportValidationError(400, _error_body("bad_request", "No.")),
            operation=OPERATION,
        )
        assert _REQUEST_ID not in str(result)

    def test_a_message_without_an_error_type_names_the_status_alone(self):
        result = translate_transport_error(
            TransportValidationError(422, json.dumps({"message": "Name is taken."})),
            operation=OPERATION,
        )
        assert str(result) == (
            "The server rejected the dictionary search (HTTP 422). The server "
            "said: Name is taken."
        )

    def test_a_404_names_the_error_type_and_quotes_the_message(self):
        result = translate_transport_error(
            TransportNotFoundError(404, _error_body("not_found", "No such query.")),
            operation=OPERATION,
        )
        assert type(result) is PicSureQueryError
        assert str(result) == (
            "The endpoint for the dictionary search returned HTTP 404, "
            "not_found. The server said: No such query."
        )

    def test_a_401_names_the_error_type_and_quotes_the_message(self):
        result = translate_transport_error(
            TransportAuthenticationError(
                401, _error_body("unauthorized", "Token expired.")
            ),
            operation=OPERATION,
        )
        assert type(result) is PicSureAuthenticationError
        assert "(HTTP 401, unauthorized)" in str(result)
        assert str(result).endswith(" The server said: Token expired.")

    def test_a_403_names_the_error_type_and_quotes_the_message(self):
        result = translate_transport_error(
            TransportAuthenticationError(403, _error_body("forbidden", "Not yours.")),
            operation=OPERATION,
        )
        assert type(result) is PicSureAuthorizationError
        assert str(result).startswith(
            "PIC-SURE refused the dictionary search (HTTP 403, forbidden). "
        )
        assert str(result).endswith(" The server said: Not yours.")

    def test_a_message_longer_than_200_characters_is_quoted_whole(self):
        long_message = "word " * 150
        result = translate_transport_error(
            TransportValidationError(400, _error_body("bad_request", long_message)),
            operation=OPERATION,
        )
        assert str(result).endswith("The server said: " + long_message.strip())

    def test_a_message_is_capped_at_1000_characters(self):
        result = translate_transport_error(
            TransportValidationError(400, _error_body("bad_request", "x" * 5000)),
            operation=OPERATION,
        )
        assert str(result).endswith("The server said: " + "x" * 1000)
        assert "x" * 1001 not in str(result)

    def test_a_token_in_the_message_is_redacted(self):
        token = "eyJhbGciOiJIUzI1NiJ9.eyJzdWIiOiJ1c2VyIn0.c2lnbmF0dXJlLXZhbHVl"
        result = translate_transport_error(
            TransportValidationError(
                400, _error_body("bad_request", f"Bad header: Bearer {token}")
            ),
            operation=OPERATION,
        )
        assert token not in str(result)

    def test_a_token_across_the_cap_is_redacted_whole(self):
        token = "eyJhbGciOiJIUzI1NiJ9.eyJzdWIiOiJ1c2VyIn0.c2lnbmF0dXJlLXZhbHVl"
        lead = "x" * 990 + " "
        escaped_token = "".join(f"\\u{ord(c):04x}" for c in token)
        body = '{"errorType":"bad_request","message":"' + lead + escaped_token + '"}'
        exc = TransportValidationError(400, body)
        assert json.loads(exc.body)["message"] == lead + token

        message = str(translate_transport_error(exc, operation=OPERATION))

        quoted = message.split("The server said: ", 1)[1]
        assert len(quoted) == 1000
        assert quoted == (lead + "<redacted token>")[:1000]
        assert token[:10] not in message

    def test_control_characters_and_whitespace_runs_become_single_spaces(self):
        result = translate_transport_error(
            TransportValidationError(
                400,
                _error_body(
                    "bad\n\x1b[31mrequest\x07",
                    "First line.\r\n\tSecond\x1b[2J line.\x07\x00\x7f   End.",
                ),
            ),
            operation=OPERATION,
        )
        assert str(result) == (
            "The server rejected the dictionary search (HTTP 400, bad [31mrequest). "
            "The server said: First line. Second [2J line. End."
        )

    def test_a_message_of_only_control_characters_keeps_the_raw_body(self):
        body = json.dumps({"message": "\x1b\x07\n"})
        result = translate_transport_error(
            TransportValidationError(400, body), operation=OPERATION
        )
        assert str(result) == (
            f"The server rejected the dictionary search (HTTP 400). The server "
            f"said: {body}"
        )

    def test_an_error_type_is_capped_at_100_characters(self):
        result = translate_transport_error(
            TransportValidationError(400, _error_body("t" * 5000, "No.")),
            operation=OPERATION,
        )
        assert str(result) == (
            "The server rejected the dictionary search (HTTP 400, "
            + "t" * 100
            + "). The server said: No."
        )

    def test_an_error_type_of_exactly_100_characters_is_named_whole(self):
        result = translate_transport_error(
            TransportValidationError(400, _error_body("t" * 99 + "z", "No.")),
            operation=OPERATION,
        )
        assert f"(HTTP 400, {'t' * 99}z)" in str(result)

    def test_an_error_type_is_cleaned_before_it_is_capped(self):
        padded = "\x1b" * 60 + " \n\t" + "a" * 60 + "\r\n\x07  " + "b" * 60 + "\x00  "
        result = translate_transport_error(
            TransportValidationError(400, _error_body(padded, "No.")),
            operation=OPERATION,
        )
        assert str(result) == (
            "The server rejected the dictionary search (HTTP 400, "
            + "a" * 60
            + " "
            + "b" * 39
            + "). The server said: No."
        )

    def test_a_token_in_the_error_type_is_redacted(self):
        token = "eyJhbGciOiJIUzI1NiJ9.eyJzdWIiOiJ1c2VyIn0.c2lnbmF0dXJlLXZhbHVl"
        result = translate_transport_error(
            TransportValidationError(400, _error_body(f"Bearer {token}", "No.")),
            operation=OPERATION,
        )
        assert token not in str(result)
        assert token[:10] not in str(result)

    @pytest.mark.parametrize("error_type", [None, 400, ["bad_request"], "", " \x1b\n"])
    def test_an_error_type_with_no_printable_text_names_the_status_alone(
        self, error_type
    ):
        result = translate_transport_error(
            TransportValidationError(400, _error_body(error_type, "No.")),
            operation=OPERATION,
        )
        assert str(result) == (
            "The server rejected the dictionary search (HTTP 400). The server said: No."
        )

    def test_c1_controls_become_spaces(self):
        result = translate_transport_error(
            TransportValidationError(
                400,
                _error_body(
                    "bad\x9b31mrequest",
                    "First\x80second\x9b2Jthird\x9d0;title\x9cfourth\x9fend",
                ),
            ),
            operation=OPERATION,
        )
        assert str(result) == (
            "The server rejected the dictionary search (HTTP 400, bad 31mrequest). "
            "The server said: First second 2Jthird 0;title fourth end"
        )

    @pytest.mark.parametrize("code_point", range(0x80, 0xA0))
    def test_every_c1_control_becomes_a_space(self, code_point):
        result = translate_transport_error(
            TransportValidationError(
                400, _error_body("bad_request", f"left{chr(code_point)}right")
            ),
            operation=OPERATION,
        )
        assert str(result).endswith("The server said: left right")

    @pytest.mark.parametrize(
        "code_point",
        [
            0x061C,
            0x200E,
            0x200F,
            0x202A,
            0x202B,
            0x202C,
            0x202D,
            0x202E,
            0x2066,
            0x2067,
            0x2068,
            0x2069,
        ],
    )
    def test_every_bidirectional_control_becomes_a_space(self, code_point):
        control = chr(code_point)
        result = translate_transport_error(
            TransportValidationError(
                400,
                _error_body(f"bad{control}request", f"left{control}right"),
            ),
            operation=OPERATION,
        )
        assert str(result) == (
            "The server rejected the dictionary search (HTTP 400, bad request). "
            "The server said: left right"
        )

    def test_a_message_of_only_bidirectional_and_c1_controls_keeps_the_raw_body(self):
        body = json.dumps({"message": "\u202e\x9b\u2066\u200f"})
        result = translate_transport_error(
            TransportValidationError(400, body), operation=OPERATION
        )
        assert str(result) == (
            f"The server rejected the dictionary search (HTTP 400). The server "
            f"said: {body}"
        )

    def test_ordinary_non_ascii_text_is_quoted_unchanged(self):
        text = (
            "\u00a1Caf\u00e9 na\u00efve \u00df\u00ff \u0416\u0443\u043a "
            "\u05e9\u05dc\u05d5\u05dd \u0645\u0631\u062d\u0628\u0627 "
            "\u67e5\u8be2 \u65e5\u672c\u8a9e \U0001f600 "
            "\U0001f469\u200d\U0001f4bb"
        )
        result = translate_transport_error(
            TransportValidationError(400, _error_body("requ\u00eate_\u67e5", text)),
            operation=OPERATION,
        )
        assert str(result) == (
            "The server rejected the dictionary search (HTTP 400, "
            "requ\u00eate_\u67e5). The server said: " + text
        )

    def test_a_lone_surrogate_in_the_message_leaves_the_text_encodable(self):
        body = '{"errorType":"bad_request","message":"bad \\ud800 thing"}'
        exc = TransportValidationError(400, body)
        assert json.loads(exc.body)["message"] == "bad \ud800 thing"

        message = str(translate_transport_error(exc, operation=OPERATION))

        assert message.encode("utf-8").decode("utf-8") == message
        assert message == (
            "The server rejected the dictionary search (HTTP 400, bad_request). "
            "The server said: bad thing"
        )

    @pytest.mark.parametrize("surrogate", ["\ud800", "\udbff", "\udc00", "\udfff"])
    def test_every_lone_surrogate_becomes_a_space(self, surrogate):
        result = translate_transport_error(
            TransportValidationError(
                400, _error_body("bad_request", f"left{surrogate}right")
            ),
            operation=OPERATION,
        )
        str(result).encode("utf-8")
        assert str(result).endswith("The server said: left right")

    def test_a_lone_surrogate_in_the_error_type_leaves_the_label_encodable(self):
        result = translate_transport_error(
            TransportValidationError(400, _error_body("bad\udfffrequest", "No.")),
            operation=OPERATION,
        )
        str(result).encode("utf-8")
        assert str(result) == (
            "The server rejected the dictionary search (HTTP 400, bad request). "
            "The server said: No."
        )

    def test_a_message_of_only_lone_surrogates_keeps_the_raw_body(self):
        body = json.dumps({"message": "\ud800\udbff"})
        result = translate_transport_error(
            TransportValidationError(400, body), operation=OPERATION
        )
        str(result).encode("utf-8")
        assert str(result) == (
            f"The server rejected the dictionary search (HTTP 400). The server "
            f"said: {body}"
        )

    def test_an_escaped_surrogate_pair_is_kept_as_its_character(self):
        body = '{"errorType":"bad_request","message":"fine \\ud83d\\ude00 here"}'
        result = translate_transport_error(
            TransportValidationError(400, body), operation=OPERATION
        )
        assert str(result).endswith("The server said: fine \U0001f600 here")

    def test_a_body_nested_too_deeply_to_decode_keeps_the_raw_body(self):
        body = "[" * 100_000 + "]" * 100_000
        result = translate_transport_error(
            TransportValidationError(400, body), operation=OPERATION
        )
        assert type(result) is PicSureValidationError
        assert str(result) == (
            "The server rejected the dictionary search (HTTP 400). The server "
            "said: " + "[" * 200
        )

    def test_a_non_json_400_keeps_the_truncated_raw_body(self):
        result = translate_transport_error(
            TransportValidationError(400, "<html>" + "x" * 500),
            operation=OPERATION,
        )
        assert str(result) == (
            "The server rejected the dictionary search (HTTP 400). The server "
            "said: " + ("<html>" + "x" * 500)[:200]
        )

    @pytest.mark.parametrize(
        "body",
        [
            json.dumps({"errorType": "bad_request", "detail": "no message here"}),
            json.dumps({"errorType": "bad_request", "message": {"nested": "x"}}),
            json.dumps({"errorType": "bad_request", "message": "  "}),
            json.dumps(["bad_request", "a list"]),
            json.dumps("a bare string"),
        ],
    )
    def test_json_without_a_string_message_keeps_the_raw_body(self, body):
        result = translate_transport_error(
            TransportValidationError(400, body), operation=OPERATION
        )
        assert str(result) == (
            "The server rejected the dictionary search (HTTP 400). The server "
            f"said: {body}"
        )

    def test_a_502_with_a_json_message_keeps_the_raw_body(self):
        body = _error_body("bad_gateway", "HPDS did not answer.")
        result = translate_transport_error(
            TransportServerError(502, body), operation=OPERATION
        )
        assert type(result) is PicSureServerError
        assert str(result) == (
            "The server failed to complete the dictionary search (HTTP 502) and "
            "may be temporarily unavailable. Try again shortly. The server said: "
            + body[:200]
        )
