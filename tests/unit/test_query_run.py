import json
import ssl
from pathlib import Path
from unittest.mock import patch

import httpx
import pytest
import respx

from picsure._models.clause import Clause, PhenotypicFilterType
from picsure._models.clause_group import ClauseGroup, GroupOperator
from picsure._models.count_result import CountResult
from picsure._models.genomic_filter import GenomicFilter
from picsure._models.query import Query
from picsure._models.query_type import QueryType
from picsure._models.session import Session
from picsure._services._hpds_paths import query_prefix
from picsure._services.query_run import (
    GLOBAL_VARIABLES,
    _resolve_query_type,
    build_query_body,
    run_async_query_to_file,
    run_query,
)
from picsure._transport.client import PicSureClient
from picsure._transport.errors import (
    TransportBackendNotConfiguredError,
    TransportConsentLookupError,
    TransportResultNotReadyError,
    TransportServerError,
    TransportServiceBusyError,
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

BASE_URL = "https://test.example.com"
TOKEN = "test-token"
QUERY_URL = f"{BASE_URL}{query_prefix('auth')}/query/sync"
OPEN_QUERY_URL = f"{BASE_URL}{query_prefix('open')}/query/sync"
QUERY_ID = "3fa85f64-5717-4562-b3fc-2c963f66afa6"


def _async_urls(backend: str) -> tuple[str, str, str]:
    """Return the submit, status and result URLs of the async query flow."""
    prefix = f"{BASE_URL}{query_prefix(backend)}/query"
    return prefix, f"{prefix}/{QUERY_ID}/status", f"{prefix}/{QUERY_ID}/result"


SUBMIT_URL, STATUS_URL, RESULT_URL = _async_urls("auth")
OPEN_SUBMIT_URL, OPEN_STATUS_URL, OPEN_RESULT_URL = _async_urls("open")

SLEEP = "picsure._services.query_run.time.sleep"


def _make_client() -> PicSureClient:
    return PicSureClient(base_url=BASE_URL, token=TOKEN)


def _simple_clause() -> Clause:
    return Clause(
        keys=["\\phs1\\sex\\"], type=PhenotypicFilterType.FILTER, categories=["Male"]
    )


def _submit_ok() -> httpx.Response:
    return httpx.Response(200, json={"picsureResultId": QUERY_ID})


def _status(value: str) -> httpx.Response:
    return httpx.Response(200, json={"status": value})


def _mock_async_result(
    content: bytes, *, backend: str = "auth", statuses: tuple[str, ...] = ("AVAILABLE",)
) -> tuple[respx.Route, respx.Route, respx.Route]:
    """Mock the submit, status and result routes of one async query.

    ``statuses`` is what successive polls answer; the last one is repeated
    for any poll after that, so a single ``AVAILABLE`` serves a happy path.
    """
    submit_url, status_url, result_url = _async_urls(backend)
    submit = respx.post(submit_url).mock(return_value=_submit_ok())
    status = respx.get(status_url).mock(
        side_effect=[_status(value) for value in statuses[:-1]]
        + [_status(statuses[-1])] * 50
    )
    result = respx.get(result_url).mock(
        return_value=httpx.Response(200, content=content)
    )
    return submit, status, result


def _request_bodies(route: respx.Route) -> list[dict]:
    return [json.loads(call.request.content) for call in route.calls]


def _simple_body(result_type: str = "DATAFRAME") -> dict[str, object]:
    return {"query": {"expectedResultType": result_type}}


class TestRunAsyncQueryToFile:
    """The shared submit, poll and download loop."""

    @respx.mock
    def test_downloads_the_result_when_the_first_poll_is_available(self, tmp_path):
        _mock_async_result(b"patient_id\nP001\n")
        target = tmp_path / "out.csv"

        with patch(SLEEP) as sleep_mock:
            run_async_query_to_file(
                _make_client(), "auth", _simple_body(), target, operation="the query"
            )

        assert target.read_bytes() == b"patient_id\nP001\n"
        assert sleep_mock.call_count == 0

    @respx.mock
    def test_the_first_poll_happens_before_any_sleep(self, tmp_path):
        _, status, _ = _mock_async_result(b"x", statuses=("PENDING", "AVAILABLE"))
        order: list[str] = []
        status.side_effect = lambda request: (
            order.append("poll"),
            _status("PENDING" if order.count("poll") == 1 else "AVAILABLE"),
        )[1]

        with patch(SLEEP, side_effect=lambda _s: order.append("sleep")):
            run_async_query_to_file(
                _make_client(),
                "auth",
                _simple_body(),
                tmp_path / "out.csv",
                operation="the query",
            )

        assert order == ["poll", "sleep", "poll"]

    @respx.mock
    def test_sleeps_double_between_polls(self, tmp_path):
        _mock_async_result(b"x", statuses=("QUEUED", "PENDING", "AVAILABLE"))

        with patch(SLEEP) as sleep_mock:
            run_async_query_to_file(
                _make_client(),
                "auth",
                _simple_body(),
                tmp_path / "out.csv",
                operation="the query",
            )

        assert [call.args[0] for call in sleep_mock.call_args_list] == [1.0, 2.0]

    @respx.mock
    def test_the_sleep_caps_at_ten_seconds(self, tmp_path):
        _mock_async_result(b"x", statuses=("PENDING",) * 6 + ("AVAILABLE",))

        with patch(SLEEP) as sleep_mock:
            run_async_query_to_file(
                _make_client(),
                "auth",
                _simple_body(),
                tmp_path / "out.csv",
                operation="the query",
            )

        intervals = [call.args[0] for call in sleep_mock.call_args_list]
        assert intervals == [1.0, 2.0, 4.0, 8.0, 10.0, 10.0]

    @respx.mock
    def test_the_budget_is_the_client_timeout(self, tmp_path, clock):
        _mock_async_result(b"x", statuses=("PENDING",))
        client = PicSureClient(base_url=BASE_URL, token=TOKEN, timeout=5.0)
        target = tmp_path / "out.csv"

        with pytest.raises(PicSureConnectionError) as info:
            run_async_query_to_file(
                client, "auth", _simple_body(), target, operation="the query"
            )

        message = str(info.value)
        assert "the query" in message
        assert QUERY_ID in message
        assert "5 seconds" in message
        assert "never reported the result available" in message
        assert "did not become ready again" not in message
        assert clock.sleeps == [1.0, 2.0, 2.0]
        assert not target.exists()

    @respx.mock
    def test_the_last_sleep_is_clamped_to_the_remaining_budget(self, tmp_path, clock):
        _mock_async_result(b"x", statuses=("PENDING",))
        client = PicSureClient(base_url=BASE_URL, token=TOKEN, timeout=12.0)

        with pytest.raises(PicSureConnectionError):
            run_async_query_to_file(
                client,
                "auth",
                _simple_body(),
                tmp_path / "out.csv",
                operation="the query",
            )

        assert clock.sleeps == [1.0, 2.0, 4.0, 5.0]
        assert clock.now == 12.0

    @respx.mock
    def test_a_wait_past_ten_minutes_is_fine_inside_a_larger_timeout(
        self, tmp_path, clock
    ):
        _mock_async_result(b"x", statuses=("PENDING",) * 65 + ("AVAILABLE",))
        client = PicSureClient(base_url=BASE_URL, token=TOKEN, timeout=1000.0)
        target = tmp_path / "out.csv"

        run_async_query_to_file(
            client, "auth", _simple_body(), target, operation="the query"
        )

        assert clock.now > 600.0
        assert target.read_bytes() == b"x"

    @respx.mock
    def test_the_budget_counts_from_before_the_submit(self, tmp_path, clock):
        """A slow submit eats into the wait, so the whole call is bounded."""
        _mock_async_result(b"x", statuses=("PENDING",))
        client = PicSureClient(base_url=BASE_URL, token=TOKEN, timeout=5.0)

        def slow_submit(request):
            clock.now += 4.5
            return _submit_ok()

        respx.post(SUBMIT_URL).mock(side_effect=slow_submit)

        with pytest.raises(PicSureConnectionError):
            run_async_query_to_file(
                client,
                "auth",
                _simple_body(),
                tmp_path / "out.csv",
                operation="the query",
            )

        assert clock.sleeps == [0.5]

    @respx.mock
    def test_an_error_status_raises_query_error_naming_the_query(self, tmp_path):
        _mock_async_result(b"x", statuses=("QUEUED", "ERROR"))
        target = tmp_path / "out.csv"

        with (
            patch(SLEEP),
            pytest.raises(PicSureQueryError) as info,
        ):
            run_async_query_to_file(
                _make_client(), "auth", _simple_body(), target, operation="the query"
            )

        message = str(info.value)
        assert QUERY_ID in message
        assert "failed" in message
        assert "the query" in message
        assert not target.exists()

    @respx.mock
    def test_a_poll_without_a_status_field_raises_query_error(self, tmp_path):
        respx.post(SUBMIT_URL).mock(return_value=_submit_ok())
        respx.get(STATUS_URL).mock(return_value=httpx.Response(200, json={}))

        with pytest.raises(PicSureQueryError, match="status field"):
            run_async_query_to_file(
                _make_client(),
                "auth",
                _simple_body(),
                tmp_path / "out.csv",
                operation="the query",
            )

    @respx.mock
    def test_resource_status_is_read_when_status_is_absent(self, tmp_path):
        respx.post(SUBMIT_URL).mock(return_value=_submit_ok())
        respx.get(STATUS_URL).mock(
            return_value=httpx.Response(200, json={"resourceStatus": "available"})
        )
        respx.get(RESULT_URL).mock(return_value=httpx.Response(200, content=b"x"))
        target = tmp_path / "out.csv"

        run_async_query_to_file(
            _make_client(), "auth", _simple_body(), target, operation="the query"
        )

        assert target.read_bytes() == b"x"

    @respx.mock
    def test_a_non_uuid_query_id_is_refused_before_any_poll(self, tmp_path):
        respx.post(SUBMIT_URL).mock(
            return_value=httpx.Response(200, json={"picsureResultId": "abc-123"})
        )
        status = respx.get(STATUS_URL).mock(return_value=_status("AVAILABLE"))

        with pytest.raises(PicSureQueryError, match="not a UUID"):
            run_async_query_to_file(
                _make_client(),
                "auth",
                _simple_body(),
                tmp_path / "out.csv",
                operation="the query",
            )

        assert status.call_count == 0

    @respx.mock
    def test_a_submit_without_a_query_id_is_refused(self, tmp_path):
        respx.post(SUBMIT_URL).mock(return_value=httpx.Response(200, json={}))

        with pytest.raises(PicSureQueryError, match="query id"):
            run_async_query_to_file(
                _make_client(),
                "auth",
                _simple_body(),
                tmp_path / "out.csv",
                operation="the query",
            )

    @respx.mock
    def test_a_404_on_the_submit_is_a_query_error(self, tmp_path):
        respx.post(SUBMIT_URL).mock(return_value=httpx.Response(404, text=""))

        with pytest.raises(PicSureQueryError, match="HTTP 404"):
            run_async_query_to_file(
                _make_client(),
                "auth",
                _simple_body(),
                tmp_path / "out.csv",
                operation="the query",
            )

    @respx.mock
    def test_a_404_on_the_status_is_a_query_error(self, tmp_path):
        respx.post(SUBMIT_URL).mock(return_value=_submit_ok())
        respx.get(STATUS_URL).mock(return_value=httpx.Response(404, text=""))

        with pytest.raises(PicSureQueryError, match="HTTP 404"):
            run_async_query_to_file(
                _make_client(),
                "auth",
                _simple_body(),
                tmp_path / "out.csv",
                operation="the query",
            )

    @respx.mock
    def test_a_404_on_the_result_is_a_query_error(self, tmp_path):
        respx.post(SUBMIT_URL).mock(return_value=_submit_ok())
        respx.get(STATUS_URL).mock(return_value=_status("AVAILABLE"))
        respx.get(RESULT_URL).mock(return_value=httpx.Response(404, text=""))
        target = tmp_path / "out.csv"

        with pytest.raises(PicSureQueryError, match="HTTP 404"):
            run_async_query_to_file(
                _make_client(), "auth", _simple_body(), target, operation="the query"
            )

        assert not target.exists()
        assert not (tmp_path / "out.csv.part").exists()

    @respx.mock
    def test_a_read_timeout_on_the_result_is_not_resent(self, tmp_path):
        respx.post(SUBMIT_URL).mock(return_value=_submit_ok())
        respx.get(STATUS_URL).mock(return_value=_status("AVAILABLE"))
        result = respx.get(RESULT_URL).mock(
            side_effect=[
                httpx.ReadTimeout("timed out"),
                httpx.Response(200, content=b"patient_id\nP001\n"),
            ]
        )
        target = tmp_path / "out.csv"

        with pytest.raises(PicSureConnectionError):
            run_async_query_to_file(
                _make_client(), "auth", _simple_body(), target, operation="the query"
            )

        assert result.call_count == 1
        assert not target.exists()

    @respx.mock
    def test_the_open_backend_uses_the_open_routes(self, tmp_path):
        submit, status, result = _mock_async_result(b"x", backend="open")
        auth_submit = respx.post(SUBMIT_URL).mock(return_value=_submit_ok())

        run_async_query_to_file(
            _make_client(),
            "open",
            _simple_body(),
            tmp_path / "out.csv",
            operation="the query",
        )

        assert [call.request.url.path for call in respx.calls] == [
            "/picsure/hpds/open/query",
            f"/picsure/hpds/open/query/{QUERY_ID}/status",
            f"/picsure/hpds/open/query/{QUERY_ID}/result",
        ]
        assert auth_submit.call_count == 0

    @respx.mock
    def test_only_the_submit_carries_the_body(self, tmp_path):
        submit, status, result = _mock_async_result(
            b"x", statuses=("PENDING", "AVAILABLE")
        )
        body = _simple_body("DATAFRAME_TIMESERIES")

        with patch(SLEEP):
            run_async_query_to_file(
                _make_client(),
                "auth",
                body,
                tmp_path / "out.csv",
                operation="the query",
            )

        assert [sent["query"] for sent in _request_bodies(submit)] == [body["query"]]
        assert status.call_count == 2
        assert result.call_count == 1
        for route in (status, result):
            for call in route.calls:
                assert call.request.method == "GET"
                assert call.request.content == b""

    @respx.mock
    def test_a_local_write_failure_leaves_no_partial_file(self, tmp_path):
        _mock_async_result(b"x")
        target = tmp_path / "out.csv"

        with (
            patch(
                "picsure._transport.client.os.replace",
                side_effect=OSError("disk full"),
            ),
            pytest.raises(OSError, match="disk full"),
        ):
            run_async_query_to_file(
                _make_client(), "auth", _simple_body(), target, operation="the query"
            )

        assert not target.exists()
        assert not (tmp_path / "out.csv.part").exists()


class TestRunQueryCount:
    @respx.mock
    def test_returns_count_result(self):
        respx.post(QUERY_URL).mock(return_value=httpx.Response(200, content=b"1234"))
        client = _make_client()
        result = run_query(client, _simple_clause(), "count", backend="auth")
        assert isinstance(result, CountResult)
        assert result.value == 1234
        assert result.margin is None
        assert result.cap is None
        assert result.obfuscated is False
        assert result.raw == "1234"

    @respx.mock
    def test_sends_correct_body(self):
        route = respx.post(QUERY_URL).mock(
            return_value=httpx.Response(200, content=b"42")
        )
        client = _make_client()
        run_query(client, _simple_clause(), "count", backend="auth")

        import json

        body = json.loads(route.calls[0].request.content)
        # The gateway selects the HPDS backend by URL path, so the body
        # must not carry a top-level resourceUUID sibling anymore.
        assert "resourceUUID" not in body
        query = body["query"]
        assert query["expectedResultType"] == "COUNT"
        # The clause's own concept path is folded into ``select`` so a
        # query's filter variables are returned without being repeated in
        # includeConcepts.
        assert query["select"] == ["\\phs1\\sex\\"]
        assert query["genomicFilters"] == []
        assert query["picsureId"] is None
        assert query["id"] is None
        pheno = query["phenotypicClause"]
        assert pheno["phenotypicFilterType"] == "FILTER"
        assert pheno["conceptPath"] == "\\phs1\\sex\\"
        assert pheno["values"] == ["Male"]
        assert pheno["not"] is False

    @respx.mock
    def test_does_not_send_authorization_filters(self):
        # PSAMA populates authorizationFilters server-side from the user's
        # token. A client-asserted list is treated as tampering and can be
        # rejected with a 401, so we must never send the key.
        route = respx.post(QUERY_URL).mock(
            return_value=httpx.Response(200, content=b"7")
        )
        client = _make_client()
        run_query(client, _simple_clause(), "count", backend="auth")

        import json

        body = json.loads(route.calls[0].request.content)
        assert "authorizationFilters" not in body["query"]

    @respx.mock
    def test_invalid_count_raises_query_error(self):
        respx.post(QUERY_URL).mock(
            return_value=httpx.Response(200, content=b"not a number")
        )
        client = _make_client()
        with pytest.raises(PicSureQueryError, match="Expected a count"):
            run_query(client, _simple_clause(), "count", backend="auth")

    @respx.mock
    def test_count_strips_surrounding_whitespace(self):
        respx.post(QUERY_URL).mock(
            return_value=httpx.Response(200, content=b"  567  \n")
        )
        client = _make_client()
        result = run_query(client, _simple_clause(), "count", backend="auth")
        assert result.value == 567
        assert result.obfuscated is False

    @respx.mock
    def test_noisy_count_preserves_margin(self):
        respx.post(QUERY_URL).mock(
            return_value=httpx.Response(200, content="11309 \u00b13".encode())
        )
        client = _make_client()
        result = run_query(client, _simple_clause(), "count", backend="auth")
        assert result.value == 11309
        assert result.margin == 3
        assert result.cap is None
        assert result.obfuscated is True

    @respx.mock
    def test_suppressed_count_has_cap_and_null_value(self):
        respx.post(QUERY_URL).mock(return_value=httpx.Response(200, content=b"< 10"))
        client = _make_client()
        result = run_query(client, _simple_clause(), "count", backend="auth")
        assert result.value is None
        assert result.margin is None
        assert result.cap == 10
        assert result.obfuscated is True

    @respx.mock
    def test_malformed_margin_raises(self):
        respx.post(QUERY_URL).mock(
            return_value=httpx.Response(200, content="10 \u00b1".encode())
        )
        client = _make_client()
        with pytest.raises(PicSureQueryError, match="Expected a count"):
            run_query(client, _simple_clause(), "count", backend="auth")

    @respx.mock
    def test_empty_response_raises(self):
        respx.post(QUERY_URL).mock(return_value=httpx.Response(200, content=b""))
        client = _make_client()
        with pytest.raises(PicSureQueryError, match="empty body"):
            run_query(client, _simple_clause(), "count", backend="auth")


class TestEmptyCountBodyDiagnostic:
    """An empty 200 body means the query probably never ran.

    Verified live: a filter whose shape does not match its concept's type
    (numeric min/max on a categorical concept, or categories on a continuous
    one) returns HTTP 200 with a zero-length body, while a merely unknown
    category value or concept path returns "0". So the empty body points at
    a filter/concept type mismatch, and the message should say so.
    """

    @respx.mock
    def test_message_suggests_the_query_was_not_run(self):
        respx.post(QUERY_URL).mock(return_value=httpx.Response(200, content=b""))
        with pytest.raises(PicSureQueryError) as exc_info:
            run_query(_make_client(), _simple_clause(), "count", backend="auth")

        message = str(exc_info.value)
        assert "was not run" in message
        assert "min/max" in message
        assert "categorical" in message

    @respx.mock
    def test_message_names_the_filtered_concept(self):
        respx.post(QUERY_URL).mock(return_value=httpx.Response(200, content=b""))
        with pytest.raises(PicSureQueryError) as exc_info:
            run_query(_make_client(), _simple_clause(), "count", backend="auth")

        assert "\\phs1\\sex\\" in str(exc_info.value)

    @respx.mock
    def test_message_names_genomic_filter_keys(self):
        respx.post(QUERY_URL).mock(return_value=httpx.Response(200, content=b""))
        query = Query(
            phenotypicFilter=None,
            includeConcepts=(),
            genomicFilters=(GenomicFilter(key="Gene_with_variant", values=("BRCA1",)),),
        )
        with pytest.raises(PicSureQueryError) as exc_info:
            run_query(_make_client(), query, "count", backend="auth")

        assert "Gene_with_variant" in str(exc_info.value)

    @respx.mock
    def test_message_does_not_blame_the_server(self):
        respx.post(QUERY_URL).mock(return_value=httpx.Response(200, content=b""))
        with pytest.raises(PicSureQueryError) as exc_info:
            run_query(_make_client(), _simple_clause(), "count", backend="auth")

        message = str(exc_info.value).lower()
        for blame in ("malformed", "broken", "invalid response", "server error"):
            assert blame not in message

    @respx.mock
    def test_names_concepts_from_a_nested_clause_group(self):
        respx.post(QUERY_URL).mock(return_value=httpx.Response(200, content=b""))
        group = ClauseGroup(
            clauses=[
                Clause(
                    keys=["\\a\\"],
                    type=PhenotypicFilterType.FILTER,
                    categories=["x"],
                ),
                ClauseGroup(
                    clauses=[
                        Clause(
                            keys=["\\b\\"],
                            type=PhenotypicFilterType.FILTER,
                            min=1.0,
                        )
                    ],
                    operator=GroupOperator.OR,
                ),
            ],
            operator=GroupOperator.AND,
        )
        with pytest.raises(PicSureQueryError) as exc_info:
            run_query(_make_client(), group, "count", backend="auth")

        message = str(exc_info.value)
        assert "\\a\\" in message
        assert "\\b\\" in message

    @respx.mock
    def test_message_without_filters_names_the_select_paths(self):
        respx.post(QUERY_URL).mock(return_value=httpx.Response(200, content=b""))
        query = Query(
            phenotypicFilter=None, includeConcepts=("\\a\\",), genomicFilters=()
        )
        with pytest.raises(PicSureQueryError) as exc_info:
            run_query(_make_client(), query, "count", backend="auth")

        message = str(exc_info.value)
        assert "returned an empty body where a count was expected" in message
        assert "HTTP 200" not in message
        assert "carried no filters, only the select paths '\\a\\'" in message
        assert "each select path" in message
        assert "min/max" not in message

    def test_summarize_request_tolerates_an_unexpected_body(self):
        from picsure._services.query_run import _summarize_request

        assert _summarize_request({}) is None
        assert _summarize_request({"query": "not-a-dict"}) is None
        summary = _summarize_request({"query": {}})
        assert summary is not None
        assert not summary.has_filters
        assert (
            summary.describe() == "The request carried no filters and no select paths."
        )


class _CertRejectingPollTransport(httpx.BaseTransport):
    """Answers the submit, then fails every poll as an untrusted certificate does."""

    def __init__(self) -> None:
        self.poll_attempts = 0

    def handle_request(self, request: httpx.Request) -> httpx.Response:
        if not request.url.path.endswith("/status"):
            return httpx.Response(200, json={"picsureResultId": QUERY_ID})
        self.poll_attempts += 1
        try:
            raise ssl.SSLCertVerificationError("certificate verify failed")
        except ssl.SSLCertVerificationError as cause:
            raise httpx.ConnectError(
                "certificate verify failed", request=request
            ) from cause


def _consent_lookup_failed() -> httpx.Response:
    return httpx.Response(
        502,
        json={
            "errorType": "consent_lookup_failed",
            "message": "Unable to resolve caller consents",
        },
    )


class TestTransientPollFailures:
    """A poll that fails for a passing reason is sent again inside the budget."""

    @staticmethod
    def _run(client: PicSureClient, target: Path) -> None:
        run_async_query_to_file(
            client, "auth", _simple_body(), target, operation="the query"
        )

    @respx.mock
    def test_a_429_poll_waits_the_retry_after_it_carries(self, tmp_path):
        _mock_async_result(b"x")
        respx.get(STATUS_URL).mock(
            side_effect=[
                httpx.Response(429, headers={"Retry-After": "7"}),
                _status("AVAILABLE"),
            ]
        )
        target = tmp_path / "out.csv"

        with patch(SLEEP) as sleep_mock:
            self._run(_make_client(), target)

        assert [call.args[0] for call in sleep_mock.call_args_list] == [7.0]
        assert target.read_bytes() == b"x"

    @respx.mock
    def test_a_429_poll_without_retry_after_waits_the_current_interval(self, tmp_path):
        _mock_async_result(b"x")
        respx.get(STATUS_URL).mock(
            side_effect=[
                _status("PENDING"),
                httpx.Response(429),
                _status("AVAILABLE"),
            ]
        )

        with patch(SLEEP) as sleep_mock:
            self._run(_make_client(), tmp_path / "out.csv")

        assert [call.args[0] for call in sleep_mock.call_args_list] == [1.0, 2.0]

    @respx.mock
    @pytest.mark.parametrize("retry_after", ["0", "-1"])
    def test_a_retry_after_below_the_interval_waits_the_interval(
        self, retry_after, tmp_path
    ):
        _mock_async_result(b"x")
        respx.get(STATUS_URL).mock(
            side_effect=[
                _status("PENDING"),
                httpx.Response(429, headers={"Retry-After": retry_after}),
                _status("AVAILABLE"),
            ]
        )
        target = tmp_path / "out.csv"

        with patch(SLEEP) as sleep_mock:
            self._run(_make_client(), target)

        assert [call.args[0] for call in sleep_mock.call_args_list] == [1.0, 2.0]
        assert target.read_bytes() == b"x"

    @respx.mock
    def test_a_consent_lookup_502_poll_is_polled_again(self, tmp_path):
        _mock_async_result(b"x")
        respx.get(STATUS_URL).mock(
            side_effect=[_consent_lookup_failed(), _status("AVAILABLE")]
        )
        target = tmp_path / "out.csv"

        with patch(SLEEP) as sleep_mock:
            self._run(_make_client(), target)

        assert [call.args[0] for call in sleep_mock.call_args_list] == [1.0]
        assert target.read_bytes() == b"x"

    @respx.mock
    def test_repeated_consent_lookup_502s_until_the_budget_passes_chain_the_cause(
        self, tmp_path, clock
    ):
        _mock_async_result(b"x")
        respx.get(STATUS_URL).mock(return_value=_consent_lookup_failed())
        client = PicSureClient(base_url=BASE_URL, token=TOKEN, timeout=5.0)

        with pytest.raises(PicSureConsentLookupError) as info:
            self._run(client, tmp_path / "out.csv")

        message = str(info.value)
        assert isinstance(info.value.__cause__, TransportConsentLookupError)
        assert QUERY_ID in message
        assert "5 seconds" in message
        assert "consent permissions" in message
        assert "Unable to resolve caller consents" in message
        assert clock.sleeps == [1.0, 2.0, 2.0]

    @respx.mock
    def test_a_502_poll_is_polled_again(self, tmp_path):
        _mock_async_result(b"x")
        respx.get(STATUS_URL).mock(
            side_effect=[httpx.Response(502, text="bad gateway"), _status("AVAILABLE")]
        )
        target = tmp_path / "out.csv"

        with patch(SLEEP) as sleep_mock:
            self._run(_make_client(), target)

        assert [call.args[0] for call in sleep_mock.call_args_list] == [1.0]
        assert target.read_bytes() == b"x"

    @respx.mock
    def test_a_read_timeout_on_a_poll_is_polled_again(self, tmp_path):
        _mock_async_result(b"x")
        respx.get(STATUS_URL).mock(
            side_effect=[httpx.ReadTimeout("timed out"), _status("AVAILABLE")]
        )
        target = tmp_path / "out.csv"

        with patch(SLEEP) as sleep_mock:
            self._run(_make_client(), target)

        assert [call.args[0] for call in sleep_mock.call_args_list] == [1.0]
        assert target.read_bytes() == b"x"

    @respx.mock
    def test_a_refused_connection_on_a_poll_is_polled_again(self, tmp_path):
        """The client resends a refused connection once itself, so two refusals
        are what it takes for the failure to reach the loop."""
        _mock_async_result(b"x")
        respx.get(STATUS_URL).mock(
            side_effect=[
                httpx.ConnectError("refused"),
                httpx.ConnectError("refused"),
                _status("AVAILABLE"),
            ]
        )
        target = tmp_path / "out.csv"

        with patch(SLEEP) as sleep_mock:
            self._run(_make_client(), target)

        assert [call.args[0] for call in sleep_mock.call_args_list] == [1.0]
        assert target.read_bytes() == b"x"

    @respx.mock
    def test_repeated_502s_until_the_budget_passes_name_the_failure(
        self, tmp_path, clock
    ):
        _mock_async_result(b"x")
        respx.get(STATUS_URL).mock(return_value=httpx.Response(502, text="bad gateway"))
        client = PicSureClient(base_url=BASE_URL, token=TOKEN, timeout=5.0)

        with pytest.raises(PicSureServerError) as info:
            self._run(client, tmp_path / "out.csv")

        message = str(info.value)
        assert "the query" in message
        assert QUERY_ID in message
        assert "5 seconds" in message
        assert "HTTP 502" in message
        assert isinstance(info.value.__cause__, TransportServerError)
        assert clock.sleeps == [1.0, 2.0, 2.0]

    @respx.mock
    def test_a_poll_that_answers_after_a_failure_clears_it_from_the_message(
        self, tmp_path, clock
    ):
        _mock_async_result(b"x")
        respx.get(STATUS_URL).mock(
            side_effect=[httpx.Response(502, text="bad gateway")]
            + [_status("PENDING")] * 20
        )
        client = PicSureClient(base_url=BASE_URL, token=TOKEN, timeout=5.0)

        with pytest.raises(PicSureConnectionError) as info:
            self._run(client, tmp_path / "out.csv")

        assert "502" not in str(info.value)

    @respx.mock
    @pytest.mark.parametrize(
        ("status", "expected"),
        [
            (400, PicSureValidationError),
            (401, PicSureAuthenticationError),
            (403, PicSureAuthorizationError),
            (404, PicSureQueryError),
        ],
    )
    def test_a_refusal_on_a_poll_raises_at_once(self, status, expected, tmp_path):
        _mock_async_result(b"x")
        poll = respx.get(STATUS_URL).mock(
            side_effect=[httpx.Response(status, text=""), _status("AVAILABLE")]
        )

        with patch(SLEEP) as sleep_mock, pytest.raises(expected):
            self._run(_make_client(), tmp_path / "out.csv")

        assert poll.call_count == 1
        assert sleep_mock.call_count == 0

    def test_a_rejected_certificate_on_a_poll_raises_at_once(self, tmp_path):
        transport = _CertRejectingPollTransport()
        client = _make_client()
        client._http = httpx.Client(base_url=BASE_URL, transport=transport)

        with patch(SLEEP) as sleep_mock, pytest.raises(PicSureTLSError):
            self._run(client, tmp_path / "out.csv")

        assert transport.poll_attempts == 1
        assert sleep_mock.call_count == 0

    @respx.mock
    def test_a_bodiless_success_poll_raises_at_once(self, tmp_path):
        """An answered poll that cannot be read is a protocol break, not a wait."""
        _mock_async_result(b"x")
        poll = respx.get(STATUS_URL).mock(
            side_effect=[httpx.Response(200, content=b""), _status("AVAILABLE")]
        )

        with patch(SLEEP) as sleep_mock, pytest.raises(PicSureQueryError) as info:
            self._run(_make_client(), tmp_path / "out.csv")

        message = str(info.value)
        assert "empty body" in message
        assert "200" in message
        assert "JSON" not in message
        assert poll.call_count == 1
        assert sleep_mock.call_count == 0

    @respx.mock
    def test_a_bodiless_redirect_poll_names_the_gateway_session(self, tmp_path):
        _mock_async_result(b"x")
        respx.get(STATUS_URL).mock(
            return_value=httpx.Response(302, headers={"Location": "/sso/login"})
        )

        with patch(SLEEP), pytest.raises(PicSureQueryError) as info:
            self._run(_make_client(), tmp_path / "out.csv")

        message = str(info.value)
        assert "302" in message
        assert "gateway session" in message
        assert "Reconnect" in message
        assert "JSON" not in message

    @respx.mock
    def test_a_502_on_the_submit_still_raises_at_once(self, tmp_path):
        respx.post(SUBMIT_URL).mock(return_value=httpx.Response(502, text="bad"))

        with patch(SLEEP) as sleep_mock, pytest.raises(PicSureServerError):
            self._run(_make_client(), tmp_path / "out.csv")

        assert sleep_mock.call_count == 0

    @respx.mock
    def test_a_502_on_the_download_still_raises_at_once(self, tmp_path):
        respx.post(SUBMIT_URL).mock(return_value=_submit_ok())
        respx.get(STATUS_URL).mock(return_value=_status("AVAILABLE"))
        result = respx.get(RESULT_URL).mock(
            return_value=httpx.Response(502, text="bad")
        )

        with patch(SLEEP) as sleep_mock, pytest.raises(PicSureServerError):
            self._run(_make_client(), tmp_path / "out.csv")

        assert result.call_count == 1
        assert sleep_mock.call_count == 0


def _result_not_ready() -> httpx.Response:
    return httpx.Response(
        409,
        json={
            "errorType": "result_not_ready",
            "message": "The result is being prepared again",
            "requestId": "req-1",
        },
    )


_UNRECOGNISED_NOT_READY_BODIES = [
    pytest.param({"errorType": "result_not_ready"}, id="missing-message"),
    pytest.param({"errorType": "result_not_ready", "message": None}, id="null-message"),
    pytest.param(
        {"errorType": "RESULT_NOT_READY", "message": "The result is being prepared"},
        id="upper-case-error-type",
    ),
]


class TestResultNotReady:
    """A download the server calls not ready goes back to polling status."""

    @staticmethod
    def _run(client: PicSureClient, target: Path) -> None:
        run_async_query_to_file(
            client, "auth", _simple_body(), target, operation="the query"
        )

    @respx.mock
    def test_download_409_repolls_then_downloads(self, tmp_path):
        respx.post(SUBMIT_URL).mock(return_value=_submit_ok())
        status = respx.get(STATUS_URL).mock(
            side_effect=[_status("AVAILABLE"), _status("PENDING"), _status("AVAILABLE")]
        )
        result = respx.get(RESULT_URL).mock(
            side_effect=[_result_not_ready(), httpx.Response(200, content=b"x")]
        )
        target = tmp_path / "out.csv"

        with patch(SLEEP) as sleep_mock:
            self._run(_make_client(), target)

        assert target.read_bytes() == b"x"
        assert status.call_count == 3
        assert result.call_count == 2
        assert [call.args[0] for call in sleep_mock.call_args_list] == [1.0, 1.0]
        assert not (tmp_path / "out.csv.part").exists()

    @respx.mock
    def test_download_409_until_budget_raises_connection_error(self, tmp_path, clock):
        respx.post(SUBMIT_URL).mock(return_value=_submit_ok())
        respx.get(STATUS_URL).mock(return_value=_status("AVAILABLE"))
        result = respx.get(RESULT_URL).mock(return_value=_result_not_ready())
        client = PicSureClient(base_url=BASE_URL, token=TOKEN, timeout=5.0)
        target = tmp_path / "out.csv"

        with pytest.raises(PicSureConnectionError) as info:
            self._run(client, target)

        message = str(info.value)
        assert type(info.value) is PicSureConnectionError
        assert isinstance(info.value.__cause__, TransportResultNotReadyError)
        assert QUERY_ID in message
        assert "5 seconds" in message
        assert "did not have a result ready" in message
        assert "The result is being prepared again" in message
        assert clock.sleeps == [1.0, 2.0, 2.0]
        assert result.call_count == 4
        assert not target.exists()

    @respx.mock
    def test_download_400_is_not_retried(self, tmp_path):
        respx.post(SUBMIT_URL).mock(return_value=_submit_ok())
        status = respx.get(STATUS_URL).mock(return_value=_status("AVAILABLE"))
        result = respx.get(RESULT_URL).mock(
            return_value=httpx.Response(
                400, json={"errorType": "bad_request", "message": "Status : ERROR"}
            )
        )

        with patch(SLEEP) as sleep_mock, pytest.raises(PicSureValidationError):
            self._run(_make_client(), tmp_path / "out.csv")

        assert status.call_count == 1
        assert result.call_count == 1
        assert sleep_mock.call_count == 0

    @respx.mock
    def test_download_409_without_error_type_is_not_retried(self, tmp_path):
        respx.post(SUBMIT_URL).mock(return_value=_submit_ok())
        respx.get(STATUS_URL).mock(return_value=_status("AVAILABLE"))
        result = respx.get(RESULT_URL).mock(
            return_value=httpx.Response(409, json={"message": "Conflict"})
        )

        with patch(SLEEP) as sleep_mock, pytest.raises(PicSureValidationError):
            self._run(_make_client(), tmp_path / "out.csv")

        assert result.call_count == 1
        assert sleep_mock.call_count == 0

    @respx.mock
    @pytest.mark.parametrize("body", _UNRECOGNISED_NOT_READY_BODIES)
    def test_download_409_the_transport_does_not_recognise_is_not_retried(
        self, tmp_path, body
    ):
        respx.post(SUBMIT_URL).mock(return_value=_submit_ok())
        status = respx.get(STATUS_URL).mock(return_value=_status("AVAILABLE"))
        result = respx.get(RESULT_URL).mock(
            side_effect=[
                httpx.Response(409, json=body),
                httpx.Response(200, content=b"x"),
            ]
        )
        target = tmp_path / "out.csv"

        with patch(SLEEP) as sleep_mock, pytest.raises(PicSureError) as info:
            self._run(_make_client(), target)

        assert type(info.value) is PicSureValidationError
        assert "the query download" in str(info.value)
        assert "HTTP 409" in str(info.value)
        assert status.call_count == 1
        assert result.call_count == 1
        assert sleep_mock.call_count == 0
        assert not target.exists()

    @respx.mock
    @pytest.mark.parametrize("body", _UNRECOGNISED_NOT_READY_BODIES)
    def test_status_409_the_transport_does_not_recognise_is_not_polled_again(
        self, tmp_path, body
    ):
        respx.post(SUBMIT_URL).mock(return_value=_submit_ok())
        status = respx.get(STATUS_URL).mock(
            side_effect=[httpx.Response(409, json=body), _status("AVAILABLE")]
        )
        result = respx.get(RESULT_URL).mock(
            return_value=httpx.Response(200, content=b"x")
        )

        with patch(SLEEP) as sleep_mock, pytest.raises(PicSureError) as info:
            self._run(_make_client(), tmp_path / "out.csv")

        assert type(info.value) is PicSureValidationError
        assert "the query status check" in str(info.value)
        assert "HTTP 409" in str(info.value)
        assert status.call_count == 1
        assert result.call_count == 0
        assert sleep_mock.call_count == 0

    @respx.mock
    def test_status_409_result_not_ready_is_polled_again(self, tmp_path):
        _mock_async_result(b"x")
        respx.get(STATUS_URL).mock(
            side_effect=[_result_not_ready(), _status("AVAILABLE")]
        )
        target = tmp_path / "out.csv"

        with patch(SLEEP) as sleep_mock:
            self._run(_make_client(), target)

        assert [call.args[0] for call in sleep_mock.call_args_list] == [1.0]
        assert target.read_bytes() == b"x"

    @respx.mock
    def test_an_error_status_after_a_download_409_raises_query_error(self, tmp_path):
        respx.post(SUBMIT_URL).mock(return_value=_submit_ok())
        respx.get(STATUS_URL).mock(side_effect=[_status("AVAILABLE"), _status("ERROR")])
        result = respx.get(RESULT_URL).mock(return_value=_result_not_ready())

        with patch(SLEEP), pytest.raises(PicSureQueryError, match="status=ERROR"):
            self._run(_make_client(), tmp_path / "out.csv")

        assert result.call_count == 1

    @respx.mock
    def test_status_409_until_budget_raises_connection_error(self, tmp_path, clock):
        respx.post(SUBMIT_URL).mock(return_value=_submit_ok())
        status = respx.get(STATUS_URL).mock(return_value=_result_not_ready())
        result = respx.get(RESULT_URL).mock(
            return_value=httpx.Response(200, content=b"x")
        )
        client = PicSureClient(base_url=BASE_URL, token=TOKEN, timeout=5.0)
        target = tmp_path / "out.csv"

        with pytest.raises(PicSureConnectionError) as info:
            self._run(client, target)

        message = str(info.value)
        assert type(info.value) is PicSureConnectionError
        assert isinstance(info.value.__cause__, TransportResultNotReadyError)
        assert QUERY_ID in message
        assert "5 seconds" in message
        assert clock.sleeps == [1.0, 2.0, 2.0]
        assert status.call_count == 4
        assert result.call_count == 0
        assert not target.exists()

    @respx.mock
    def test_a_404_status_after_a_download_409_raises_query_error_at_once(
        self, tmp_path
    ):
        respx.post(SUBMIT_URL).mock(return_value=_submit_ok())
        status = respx.get(STATUS_URL).mock(
            side_effect=[_status("AVAILABLE"), httpx.Response(404)]
        )
        result = respx.get(RESULT_URL).mock(return_value=_result_not_ready())

        with patch(SLEEP) as sleep_mock, pytest.raises(PicSureQueryError):
            self._run(_make_client(), tmp_path / "out.csv")

        assert status.call_count == 2
        assert result.call_count == 1
        assert [call.args[0] for call in sleep_mock.call_args_list] == [1.0]

    @respx.mock
    def test_budget_after_a_download_409_says_the_result_was_not_ready_again(
        self, tmp_path, clock
    ):
        respx.post(SUBMIT_URL).mock(return_value=_submit_ok())
        respx.get(STATUS_URL).mock(
            side_effect=lambda request: _status(
                "AVAILABLE" if result.call_count == 0 else "PENDING"
            )
        )
        result = respx.get(RESULT_URL).mock(return_value=_result_not_ready())
        client = PicSureClient(base_url=BASE_URL, token=TOKEN, timeout=5.0)
        target = tmp_path / "out.csv"

        with pytest.raises(PicSureConnectionError) as info:
            self._run(client, target)

        message = str(info.value)
        assert type(info.value) is PicSureConnectionError
        assert QUERY_ID in message
        assert "5 seconds" in message
        assert "was not ready when it was downloaded" in message
        assert "did not become ready again" in message
        assert "never reported the result available" not in message
        assert result.call_count == 1
        assert not target.exists()


def _service_busy() -> httpx.Response:
    return httpx.Response(
        503,
        json={
            "errorType": "service_unavailable",
            "message": "Another request for this query is still in progress. Try "
            "again shortly.",
            "requestId": "req-2",
        },
    )


def _backend_not_configured() -> httpx.Response:
    return httpx.Response(
        503,
        json={
            "errorType": "backend_not_configured",
            "message": "HPDS backend 'auth' is not configured in this deployment",
            "requestId": "req-3",
        },
    )


class TestServiceUnavailable:
    """A busy download is waited out; an unconfigured backend fails at once."""

    @staticmethod
    def _run(client: PicSureClient, target: Path) -> None:
        run_async_query_to_file(
            client, "auth", _simple_body(), target, operation="the query"
        )

    @respx.mock
    def test_download_503_service_unavailable_waits_then_downloads(self, tmp_path):
        respx.post(SUBMIT_URL).mock(return_value=_submit_ok())
        status = respx.get(STATUS_URL).mock(return_value=_status("AVAILABLE"))
        result = respx.get(RESULT_URL).mock(
            side_effect=[
                _service_busy(),
                _service_busy(),
                httpx.Response(200, content=b"x"),
            ]
        )
        target = tmp_path / "out.csv"

        with patch(SLEEP) as sleep_mock:
            self._run(_make_client(), target)

        assert target.read_bytes() == b"x"
        assert result.call_count == 3
        assert status.call_count == 3
        assert [call.args[0] for call in sleep_mock.call_args_list] == [1.0, 2.0]
        assert not (tmp_path / "out.csv.part").exists()

    @respx.mock
    def test_download_503_service_unavailable_until_budget_raises_server_error(
        self, tmp_path, clock
    ):
        respx.post(SUBMIT_URL).mock(return_value=_submit_ok())
        respx.get(STATUS_URL).mock(return_value=_status("AVAILABLE"))
        result = respx.get(RESULT_URL).mock(return_value=_service_busy())
        client = PicSureClient(base_url=BASE_URL, token=TOKEN, timeout=5.0)
        target = tmp_path / "out.csv"

        with pytest.raises(PicSureServerError) as info:
            self._run(client, target)

        message = str(info.value)
        assert isinstance(info.value.__cause__, TransportServiceBusyError)
        assert QUERY_ID in message
        assert "5 seconds" in message
        assert "still busy with another request" in message
        assert "still in progress" in message
        assert clock.sleeps == [1.0, 2.0, 2.0]
        assert result.call_count == 4
        assert not target.exists()

    @respx.mock
    def test_download_503_backend_not_configured_fails_at_once(self, tmp_path):
        respx.post(SUBMIT_URL).mock(return_value=_submit_ok())
        status = respx.get(STATUS_URL).mock(return_value=_status("AVAILABLE"))
        result = respx.get(RESULT_URL).mock(return_value=_backend_not_configured())
        target = tmp_path / "out.csv"

        with patch(SLEEP) as sleep_mock, pytest.raises(PicSureServerError) as info:
            self._run(_make_client(), target)

        message = str(info.value)
        assert isinstance(info.value.__cause__, TransportBackendNotConfiguredError)
        assert "the query download" in message
        assert "server configuration error" in message
        assert "is not configured in this deployment" in message
        assert status.call_count == 1
        assert result.call_count == 1
        assert sleep_mock.call_count == 0
        assert not target.exists()

    @respx.mock
    def test_status_503_backend_not_configured_fails_at_once(self, tmp_path):
        respx.post(SUBMIT_URL).mock(return_value=_submit_ok())
        status = respx.get(STATUS_URL).mock(return_value=_backend_not_configured())
        result = respx.get(RESULT_URL).mock(
            return_value=httpx.Response(200, content=b"x")
        )

        with patch(SLEEP) as sleep_mock, pytest.raises(PicSureServerError) as info:
            self._run(_make_client(), tmp_path / "out.csv")

        assert "the query status check" in str(info.value)
        assert "server configuration error" in str(info.value)
        assert status.call_count == 1
        assert result.call_count == 0
        assert sleep_mock.call_count == 0

    @respx.mock
    def test_submit_503_backend_not_configured_fails_at_once(self, tmp_path):
        submit = respx.post(SUBMIT_URL).mock(return_value=_backend_not_configured())
        status = respx.get(STATUS_URL).mock(return_value=_status("AVAILABLE"))

        with patch(SLEEP) as sleep_mock, pytest.raises(PicSureServerError) as info:
            self._run(_make_client(), tmp_path / "out.csv")

        assert "the query submit" in str(info.value)
        assert "server configuration error" in str(info.value)
        assert submit.call_count == 1
        assert status.call_count == 0
        assert sleep_mock.call_count == 0

    @respx.mock
    def test_status_503_service_unavailable_is_polled_again(self, tmp_path):
        _mock_async_result(b"x")
        respx.get(STATUS_URL).mock(side_effect=[_service_busy(), _status("AVAILABLE")])
        target = tmp_path / "out.csv"

        with patch(SLEEP) as sleep_mock:
            self._run(_make_client(), target)

        assert [call.args[0] for call in sleep_mock.call_args_list] == [1.0]
        assert target.read_bytes() == b"x"

    @respx.mock
    def test_variant_count_503_backend_not_configured_names_the_configuration(
        self,
    ):
        respx.post(QUERY_URL).mock(return_value=_backend_not_configured())

        with pytest.raises(PicSureServerError) as info:
            run_query(_make_client(), _genomic_query(), "variant_count", backend="auth")

        assert "server configuration error" in str(info.value)


class TestRunQueryParticipant:
    """Participant results come from the server's job flow, not /query/sync."""

    @respx.mock
    def test_returns_dataframe(self, participant_response):
        _mock_async_result(participant_response)
        client = _make_client()
        df = run_query(client, _simple_clause(), "participant", backend="auth")
        assert len(df) == 5
        assert "patient_id" in df.columns
        assert "sex" in df.columns

    @respx.mock
    def test_never_posts_to_the_sync_route(self):
        sync = respx.post(QUERY_URL).mock(
            return_value=httpx.Response(400, text="served asynchronously")
        )
        _mock_async_result(b"id\n1\n")

        run_query(_make_client(), _simple_clause(), "participant", backend="auth")

        assert sync.call_count == 0

    @respx.mock
    def test_sends_participant_result_type_with_the_submit(self):
        submit, status, result = _mock_async_result(b"id\n1\n")
        client = _make_client()
        run_query(client, _simple_clause(), "participant", backend="auth")

        assert _request_bodies(submit)[0]["query"]["expectedResultType"] == (
            "DATAFRAME"
        )
        for route in (status, result):
            assert route.call_count == 1
            assert route.calls[0].request.content == b""

    @respx.mock
    def test_waits_for_a_pending_query(self):
        _mock_async_result(b"id\n1\n", statuses=("QUEUED", "PENDING", "AVAILABLE"))

        with patch(SLEEP) as sleep_mock:
            df = run_query(
                _make_client(), _simple_clause(), "participant", backend="auth"
            )

        assert len(df) == 1
        assert [call.args[0] for call in sleep_mock.call_args_list] == [1.0, 2.0]

    @respx.mock
    def test_a_query_that_outlives_the_timeout_is_a_connection_error(self, clock):
        _mock_async_result(b"id\n1\n", statuses=("PENDING",))
        client = PicSureClient(base_url=BASE_URL, token=TOKEN, timeout=3.0)

        with pytest.raises(PicSureConnectionError, match="3 seconds"):
            run_query(client, _simple_clause(), "participant", backend="auth")

    @respx.mock
    def test_a_failed_query_is_a_query_error(self):
        _mock_async_result(b"id\n1\n", statuses=("ERROR",))

        with pytest.raises(PicSureQueryError, match=QUERY_ID):
            run_query(_make_client(), _simple_clause(), "participant", backend="auth")

    @respx.mock
    def test_empty_csv_returns_empty_dataframe(self):
        _mock_async_result(b"")
        client = _make_client()
        df = run_query(client, _simple_clause(), "participant", backend="auth")
        assert len(df) == 0


class TestRunQueryTimestamp:
    @respx.mock
    def test_sends_timestamp_result_type_with_the_submit(self):
        submit, status, result = _mock_async_result(b"id,date,val\n1,2024-01-01,120\n")
        client = _make_client()
        run_query(client, _simple_clause(), "timestamp", backend="auth")

        assert _request_bodies(submit)[0]["query"]["expectedResultType"] == (
            "DATAFRAME_TIMESERIES"
        )
        for route in (status, result):
            assert route.call_count == 1
            assert route.calls[0].request.content == b""

    @respx.mock
    def test_returns_dataframe(self):
        csv = b"patient_id,variable,date,value\nP001,bp,2024-01-15,120\n"
        _mock_async_result(csv)
        client = _make_client()
        df = run_query(client, _simple_clause(), "timestamp", backend="auth")
        assert len(df) == 1
        assert "date" in df.columns


class TestRunQueryParticipantMalformed:
    @respx.mock
    def test_inconsistent_columns_raises_query_error(self):
        # Rows with mismatched field counts trigger pandas ParserError.
        # We wrap that as PicSureQueryError with a preview so the user
        # sees an actionable message instead of a raw pandas traceback.
        body = b"a,b,c\n1,2,3\n4,5,6,7,8\n"
        _mock_async_result(body)
        client = _make_client()
        with pytest.raises(PicSureQueryError, match="malformed CSV"):
            run_query(client, _simple_clause(), "participant", backend="auth")

    @respx.mock
    def test_malformed_csv_error_includes_preview(self):
        # The preview in the error message lets the user spot a proxy
        # error page or truncated response without enabling debug logs.
        body = b"a,b,c\n1,2,3\n4,5,6,7,8\nmarker-xyz\n"
        _mock_async_result(body)
        client = _make_client()
        with pytest.raises(PicSureQueryError) as excinfo:
            run_query(client, _simple_clause(), "participant", backend="auth")
        assert "a,b,c" in str(excinfo.value)

    @respx.mock
    def test_non_utf8_bytes_raises_query_error(self):
        # Bytes that aren't valid UTF-8 should produce a PicSureQueryError
        # rather than leaking a raw UnicodeDecodeError.
        body = b"\xff\xfe\x00\x00invalid utf-8"
        _mock_async_result(body)
        client = _make_client()
        with pytest.raises(PicSureQueryError, match="malformed CSV"):
            run_query(client, _simple_clause(), "participant", backend="auth")

    @respx.mock
    def test_empty_response_still_returns_empty_dataframe(self):
        # Regression guard: empty body is a legitimate "no rows" signal,
        # not a parse error.
        _mock_async_result(b"")
        client = _make_client()
        df = run_query(client, _simple_clause(), "participant", backend="auth")
        assert len(df) == 0

    @respx.mock
    def test_whitespace_only_response_returns_empty_dataframe(self):
        _mock_async_result(b"   \n")
        client = _make_client()
        df = run_query(client, _simple_clause(), "participant", backend="auth")
        assert len(df) == 0


class TestRunQueryCrossCount:
    @respx.mock
    def test_sends_cross_count_result_type(self):
        route = respx.post(QUERY_URL).mock(
            return_value=httpx.Response(200, content=b'{"\\\\phs000001\\\\": "42"}')
        )
        client = _make_client()
        run_query(client, _simple_clause(), "cross_count", backend="auth")

        import json

        body = json.loads(route.calls[0].request.content)
        assert body["query"]["expectedResultType"] == "CROSS_COUNT"

    @respx.mock
    def test_cross_count_body_includes_filter_concepts(self):
        # cross_count flows through the same select-folding, so the filter
        # variable lands in the wire select and is therefore cross-counted
        # alongside any includeConcepts.
        route = respx.post(QUERY_URL).mock(
            return_value=httpx.Response(200, content=b'{"\\\\phs1\\\\sex\\\\": "42"}')
        )
        run_query(_make_client(), _simple_clause(), "cross_count", backend="auth")

        import json

        body = json.loads(route.calls[0].request.content)
        assert body["query"]["select"] == ["\\phs1\\sex\\"]

    @respx.mock
    def test_returns_dict_of_count_results(self):
        # Mirrors the real server shape: concept_path -> count string.
        # Includes one of each count shape (exact, noisy, suppressed).
        payload = (
            '{"\\\\phs000001\\\\consent_a\\\\": "42",'
            ' "\\\\phs000001\\\\consent_b\\\\": "11309 \u00b13",'
            ' "\\\\phs000002\\\\": "< 10"}'
        ).encode()
        respx.post(QUERY_URL).mock(return_value=httpx.Response(200, content=payload))
        client = _make_client()
        result = run_query(client, _simple_clause(), "cross_count", backend="auth")

        assert isinstance(result, dict)
        assert set(result.keys()) == {
            "\\phs000001\\consent_a\\",
            "\\phs000001\\consent_b\\",
            "\\phs000002\\",
        }
        exact = result["\\phs000001\\consent_a\\"]
        assert isinstance(exact, CountResult)
        assert exact.value == 42
        assert exact.obfuscated is False

        noisy = result["\\phs000001\\consent_b\\"]
        assert noisy.value == 11309
        assert noisy.margin == 3

        suppressed = result["\\phs000002\\"]
        assert suppressed.value is None
        assert suppressed.cap == 10

    @respx.mock
    def test_malformed_json_raises(self):
        respx.post(QUERY_URL).mock(
            return_value=httpx.Response(200, content=b"not json")
        )
        client = _make_client()
        with pytest.raises(PicSureQueryError, match="cross-count"):
            run_query(client, _simple_clause(), "cross_count", backend="auth")

    @respx.mock
    def test_non_object_json_raises(self):
        respx.post(QUERY_URL).mock(return_value=httpx.Response(200, content=b"[1,2,3]"))
        client = _make_client()
        with pytest.raises(PicSureQueryError, match="cross-count"):
            run_query(client, _simple_clause(), "cross_count", backend="auth")

    @respx.mock
    def test_invalid_count_value_raises(self):
        respx.post(QUERY_URL).mock(
            return_value=httpx.Response(200, content=b'{"\\\\p\\\\": "banana"}')
        )
        client = _make_client()
        with pytest.raises(PicSureQueryError, match="Expected a count"):
            run_query(client, _simple_clause(), "cross_count", backend="auth")

    @respx.mock
    def test_integer_values_direct_hpds_shape(self):
        # When HPDS is queried directly (no aggregate-obfuscation proxy),
        # CountV3Processor.runCrossCounts returns Map<String, Integer>,
        # serialized as integer values: {"\\path\\": 42}.
        payload = b'{"\\\\phs000007\\\\": 42, "\\\\phs000013\\\\": 100}'
        respx.post(QUERY_URL).mock(return_value=httpx.Response(200, content=payload))
        client = _make_client()
        result = run_query(client, _simple_clause(), "cross_count", backend="auth")

        assert isinstance(result, dict)
        assert set(result.keys()) == {"\\phs000007\\", "\\phs000013\\"}

        first = result["\\phs000007\\"]
        assert isinstance(first, CountResult)
        assert first.value == 42
        assert first.margin is None
        assert first.cap is None
        assert first.raw == "42"
        assert first.obfuscated is False

        second = result["\\phs000013\\"]
        assert second.value == 100
        assert second.obfuscated is False

    @respx.mock
    def test_mixed_integers_and_count_strings(self):
        # A response mixing integers (direct HPDS) and count strings
        # (aggregate-obfuscation proxy) should parse both correctly.
        payload = (
            '{"\\\\a\\\\": 42, "\\\\b\\\\": "100 \u00b13", "\\\\c\\\\": "< 10"}'
        ).encode()
        respx.post(QUERY_URL).mock(return_value=httpx.Response(200, content=payload))
        client = _make_client()
        result = run_query(client, _simple_clause(), "cross_count", backend="auth")

        assert result["\\a\\"].value == 42
        assert result["\\a\\"].obfuscated is False

        assert result["\\b\\"].value == 100
        assert result["\\b\\"].margin == 3

        assert result["\\c\\"].value is None
        assert result["\\c\\"].cap == 10

    @respx.mock
    def test_boolean_value_raises(self):
        # True/False are technically `int` subclasses in Python; the guard
        # ``not isinstance(v, bool)`` must route them through the string
        # parser, which then fails as expected.
        respx.post(QUERY_URL).mock(
            return_value=httpx.Response(200, content=b'{"\\\\x\\\\": true}')
        )
        client = _make_client()
        with pytest.raises(PicSureQueryError, match="Expected a count"):
            run_query(client, _simple_clause(), "cross_count", backend="auth")


class TestRunQueryWithClauseGroup:
    @respx.mock
    def test_clause_group_serialized(self):
        route = respx.post(QUERY_URL).mock(
            return_value=httpx.Response(200, content=b"100")
        )
        age = Clause(keys=["\\age\\"], type=PhenotypicFilterType.FILTER, min=40.0)
        group = ClauseGroup(
            clauses=[_simple_clause(), age],
            operator=GroupOperator.AND,
        )
        client = _make_client()
        run_query(client, group, "count", backend="auth")

        import json

        body = json.loads(route.calls[0].request.content)
        pheno = body["query"]["phenotypicClause"]
        assert pheno["operator"] == "AND"
        assert pheno["not"] is False
        assert len(pheno["phenotypicClauses"]) == 2

    @respx.mock
    def test_query_with_filter_and_include_concepts(self):
        # A Query carrying both a phenotypic filter and includeConcepts lifts
        # the concepts to the top-level ``select`` array and serializes the
        # filter as ``phenotypicClause``. The filter's own concept path is
        # appended after the explicit includeConcepts.
        route = respx.post(QUERY_URL).mock(
            return_value=httpx.Response(200, content=b"100")
        )
        query = Query(
            phenotypicFilter=_simple_clause(),
            includeConcepts=("\\out_a\\", "\\out_b\\"),
        )
        client = _make_client()
        run_query(client, query, "count", backend="auth")

        import json

        body = json.loads(route.calls[0].request.content)
        assert body["query"]["select"] == ["\\out_a\\", "\\out_b\\", "\\phs1\\sex\\"]
        pheno = body["query"]["phenotypicClause"]
        assert pheno is not None
        assert pheno["phenotypicFilterType"] == "FILTER"

    @respx.mock
    def test_include_only_query_yields_null_phenotypic(self):
        route = respx.post(QUERY_URL).mock(
            return_value=httpx.Response(200, content=b"100")
        )
        query = Query(includeConcepts=("\\a\\", "\\b\\"))
        client = _make_client()
        run_query(client, query, "count", backend="auth")

        import json

        body = json.loads(route.calls[0].request.content)
        assert body["query"]["phenotypicClause"] is None
        assert body["query"]["select"] == ["\\a\\", "\\b\\"]

    @respx.mock
    def test_bare_clause_selects_filter_concepts(self):
        # A bare clause with no includeConcepts still returns its filtered
        # variable as an output column — previously this select was empty
        # and only the participant ID came back.
        route = respx.post(QUERY_URL).mock(
            return_value=httpx.Response(200, content=b"100")
        )
        client = _make_client()
        run_query(client, _simple_clause(), "count", backend="auth")

        import json

        body = json.loads(route.calls[0].request.content)
        assert body["query"]["select"] == ["\\phs1\\sex\\"]
        assert body["query"]["phenotypicClause"] is not None


class TestSelectIncludesFilterConcepts:
    """Filter variables are returned as output columns without includeConcepts."""

    def _select_for(self, query) -> list[str]:
        submit, _, _ = _mock_async_result(b"1")
        run_query(_make_client(), query, "participant", backend="auth")

        select = _request_bodies(submit)[0]["query"]["select"]
        assert tuple(select[: len(GLOBAL_VARIABLES)]) == GLOBAL_VARIABLES
        return select[len(GLOBAL_VARIABLES) :]

    @respx.mock
    def test_bare_clause_group_selects_all_filter_concepts(self):
        age = Clause(keys=["\\age\\"], type=PhenotypicFilterType.FILTER, min=40.0)
        group = ClauseGroup(clauses=[_simple_clause(), age], operator=GroupOperator.AND)
        assert self._select_for(group) == ["\\phs1\\sex\\", "\\age\\"]

    @respx.mock
    def test_nested_group_collects_every_path_in_order(self):
        age = Clause(keys=["\\age\\"], type=PhenotypicFilterType.FILTER, min=40.0)
        bmi = Clause(keys=["\\bmi\\"], type=PhenotypicFilterType.FILTER, min=18.0)
        inner = ClauseGroup(clauses=[age, bmi], operator=GroupOperator.OR)
        outer = ClauseGroup(
            clauses=[_simple_clause(), inner], operator=GroupOperator.AND
        )
        assert self._select_for(outer) == ["\\phs1\\sex\\", "\\age\\", "\\bmi\\"]

    @respx.mock
    def test_multi_key_clause_contributes_all_keys(self):
        multi = Clause(keys=["\\a\\", "\\b\\"], type=PhenotypicFilterType.ANYRECORD)
        assert self._select_for(multi) == ["\\a\\", "\\b\\"]

    @respx.mock
    def test_include_concepts_come_first_then_filter_vars(self):
        query = Query(
            phenotypicFilter=_simple_clause(),
            includeConcepts=("\\out_a\\",),
        )
        assert self._select_for(query) == ["\\out_a\\", "\\phs1\\sex\\"]

    @respx.mock
    def test_overlap_is_deduped_and_filter_only_var_appended(self):
        # The group filters on sex AND age; age is also explicitly included.
        # age must appear once in its includeConcepts slot (dedup), while the
        # filter-only sex var is appended after — so both the append and the
        # dedup are load-bearing (the assertion fails if either is dropped).
        age = Clause(keys=["\\age\\"], type=PhenotypicFilterType.FILTER, min=40.0)
        group = ClauseGroup(clauses=[_simple_clause(), age], operator=GroupOperator.AND)
        query = Query(phenotypicFilter=group, includeConcepts=("\\age\\", "\\out_b\\"))
        assert self._select_for(query) == ["\\age\\", "\\out_b\\", "\\phs1\\sex\\"]

    @respx.mock
    def test_duplicate_path_across_clauses_is_deduped(self):
        # Two clauses filter the SAME concept path (age > 40 AND age < 80).
        # The path must appear only once in select — this is the case the
        # dict.fromkeys dedup in _split() exists to collapse.
        low = Clause(keys=["\\age\\"], type=PhenotypicFilterType.FILTER, min=40.0)
        high = Clause(keys=["\\age\\"], type=PhenotypicFilterType.FILTER, max=80.0)
        group = ClauseGroup(clauses=[low, high], operator=GroupOperator.AND)
        assert self._select_for(group) == ["\\age\\"]

    @respx.mock
    def test_include_only_query_unaffected(self):
        query = Query(includeConcepts=("\\a\\", "\\b\\"))
        assert self._select_for(query) == ["\\a\\", "\\b\\"]


class TestRunQueryValidation:
    def test_invalid_query_type_raises(self):
        client = _make_client()
        with pytest.raises(PicSureValidationError, match="not a valid query type"):
            run_query(client, _simple_clause(), "invalid", backend="auth")

    def test_plain_dict_query_raises_validation_error(self):
        # A plain dict is not a Clause or ClauseGroup. We want an
        # actionable PicSureValidationError, not an AttributeError from
        # some internal accessor that assumes the API shape.
        client = _make_client()
        with pytest.raises(
            PicSureValidationError,
            match="Clause, ClauseGroup, or Query",
        ):
            run_query(
                client,
                {"keys": ["\\phs1\\sex\\"]},  # type: ignore[arg-type]
                "count",
                backend="auth",
            )


class TestRunQueryErrors:
    @respx.mock
    def test_consent_denied_raises_typed_error(self):
        respx.post(QUERY_URL).mock(
            return_value=httpx.Response(
                403,
                json={
                    "errorType": "consent_denied",
                    "message": "You no longer have consent for this saved result",
                },
            )
        )

        with pytest.raises(PicSureConsentDeniedError) as exc_info:
            run_query(_make_client(), _simple_clause(), "count", backend="auth")

        exc = exc_info.value
        assert exc.status_code == 403
        assert exc.error_type == "consent_denied"
        assert exc.server_message == "You no longer have consent for this saved result"

    @respx.mock
    def test_variant_consent_lookup_failure_is_not_unsupported(self):
        route = respx.post(QUERY_URL).mock(
            return_value=httpx.Response(
                502,
                json={
                    "errorType": "consent_lookup_failed",
                    "message": "Unable to resolve caller consents",
                },
            )
        )

        with pytest.raises(PicSureConsentLookupError) as exc_info:
            run_query(_make_client(), _simple_clause(), "variant_count", backend="auth")

        exc = exc_info.value
        assert exc.status_code == 502
        assert exc.error_type == "consent_lookup_failed"
        assert exc.server_message == "Unable to resolve caller consents"
        assert route.call_count == 1

    @respx.mock
    def test_401_raises_auth_error(self):
        respx.post(QUERY_URL).mock(
            return_value=httpx.Response(401, text="Unauthorized")
        )

        with pytest.raises(PicSureAuthError):
            run_query(_make_client(), _simple_clause(), "count", backend="auth")

    @respx.mock
    def test_server_error_raises_connection_error(self):
        respx.post(QUERY_URL).mock(
            return_value=httpx.Response(500, text="Internal Server Error")
        )
        client = _make_client()
        with pytest.raises(PicSureConnectionError, match="query"):
            run_query(client, _simple_clause(), "count", backend="auth")

    @respx.mock
    def test_network_error_raises_connection_error(self):
        respx.post(QUERY_URL).mock(side_effect=httpx.ConnectError("Connection refused"))
        client = _make_client()
        with pytest.raises(PicSureConnectionError):
            run_query(client, _simple_clause(), "count", backend="auth")


class TestQueryTypeMemberInput:
    def test_count_member_resolves_to_wire_format(self):
        assert _resolve_query_type(QueryType.COUNT) == "COUNT"

    def test_participant_member_resolves_to_wire_format(self):
        assert _resolve_query_type(QueryType.PARTICIPANT) == "DATAFRAME"

    def test_timestamp_member_resolves_to_wire_format(self):
        assert _resolve_query_type(QueryType.TIMESTAMP) == "DATAFRAME_TIMESERIES"

    def test_cross_count_member_resolves_to_wire_format(self):
        assert _resolve_query_type(QueryType.CROSS_COUNT) == "CROSS_COUNT"

    def test_string_input_still_works(self):
        # Backwards compat — string path is untouched.
        assert _resolve_query_type("count") == "COUNT"

    def test_string_input_case_insensitive(self):
        assert _resolve_query_type("COUNT") == "COUNT"

    def test_string_input_strips_whitespace(self):
        assert _resolve_query_type("  count  ") == "COUNT"

    def test_non_member_non_string_raises(self):
        with pytest.raises(
            PicSureValidationError,
            match=r"not a valid query type.*count",
        ):
            _resolve_query_type(42)  # type: ignore[arg-type]


class TestRunQueryWithQueryTypeMember:
    @respx.mock
    def test_count_query_with_member_sets_wire_format(self):
        # Mirrors the existing TestRunQueryCount style — proves a QueryType
        # member flows end-to-end through run_query and produces the same
        # wire body as the equivalent string.
        route = respx.post(QUERY_URL).mock(
            return_value=httpx.Response(200, content=b"42"),
        )

        client = _make_client()
        result = run_query(
            client,
            _simple_clause(),
            QueryType.COUNT,
            backend="auth",
        )

        assert isinstance(result, CountResult)
        assert result.value == 42

        import json

        body = json.loads(route.calls[0].request.content)
        assert body["query"]["expectedResultType"] == "COUNT"


class TestSessionRunQueryWithMember:
    @respx.mock
    def test_session_run_query_accepts_query_type_member(self):
        # Confirms the member form flows through Session.runQuery, not
        # just the lower-level run_query function.
        respx.post(QUERY_URL).mock(
            return_value=httpx.Response(200, content=b"7"),
        )

        client = _make_client()
        session = Session(
            client=client,
            user_email="test@example.com",
            token_expiration="N/A",
        )

        result = session.runQuery(_simple_clause(), type=QueryType.COUNT)

        assert isinstance(result, CountResult)
        assert result.value == 7


class TestRunQueryBackendRouting:
    @respx.mock
    def test_auth_backend_uses_auth_path(self):
        auth = respx.post(QUERY_URL).mock(
            return_value=httpx.Response(200, content=b"1"),
        )
        open_route = respx.post(OPEN_QUERY_URL).mock(
            return_value=httpx.Response(200, content=b"99"),
        )
        client = _make_client()

        result = run_query(client, _simple_clause(), "count", backend="auth")

        assert isinstance(result, CountResult)
        assert result.value == 1
        assert auth.call_count == 1
        assert open_route.call_count == 0

    @respx.mock
    def test_open_backend_routes_to_open_path(self):
        # BDC's API gateway 401s open-access requests on the auth sync
        # endpoint.  Open-only deployments must use the open path.
        auth = respx.post(QUERY_URL).mock(
            return_value=httpx.Response(401, text="Unauthorized"),
        )
        open_route = respx.post(OPEN_QUERY_URL).mock(
            return_value=httpx.Response(200, content=b"42"),
        )
        client = _make_client()

        result = run_query(client, _simple_clause(), "count", backend="open")

        assert isinstance(result, CountResult)
        assert result.value == 42
        assert auth.call_count == 0
        assert open_route.call_count == 1
        assert open_route.calls[0].request.headers["Authorization"] == f"Bearer {TOKEN}"

    @respx.mock
    def test_open_path_preserves_body_shape(self):
        # The open endpoint accepts the same body shape as auth; we should
        # not start emitting a different shape just because we're routing
        # to /picsure/hpds/open/query/sync.
        route = respx.post(OPEN_QUERY_URL).mock(
            return_value=httpx.Response(200, content=b"7"),
        )
        client = _make_client()
        run_query(client, _simple_clause(), "count", backend="open")

        import json

        body = json.loads(route.calls[0].request.content)
        assert "resourceUUID" not in body
        query = body["query"]
        assert query["expectedResultType"] == "COUNT"
        assert "authorizationFilters" not in query
        assert query["picsureId"] is None
        assert query["id"] is None

    @respx.mock
    def test_session_with_open_backend_routes_to_open(self):
        open_route = respx.post(OPEN_QUERY_URL).mock(
            return_value=httpx.Response(200, content=b"3"),
        )
        auth = respx.post(QUERY_URL).mock(
            return_value=httpx.Response(401, text="Unauthorized"),
        )
        client = _make_client()
        session = Session(
            client=client,
            user_email="anonymous",
            token_expiration="N/A",
            backend="open",
        )

        result = session.runQuery(_simple_clause(), type=QueryType.COUNT)

        assert isinstance(result, CountResult)
        assert result.value == 3
        assert open_route.call_count == 1
        assert auth.call_count == 0

    @respx.mock
    def test_open_backend_participant_query_uses_the_open_job_routes(self):
        _mock_async_result(b"patient_id\nP001\n", backend="open")
        auth_submit = respx.post(SUBMIT_URL).mock(return_value=_submit_ok())

        df = run_query(_make_client(), _simple_clause(), "participant", backend="open")

        assert len(df) == 1
        assert auth_submit.call_count == 0
        assert [call.request.url.path for call in respx.calls] == [
            "/picsure/hpds/open/query",
            f"/picsure/hpds/open/query/{QUERY_ID}/status",
            f"/picsure/hpds/open/query/{QUERY_ID}/result",
        ]

    @respx.mock
    def test_session_default_backend_routes_to_auth(self):
        auth = respx.post(QUERY_URL).mock(
            return_value=httpx.Response(200, content=b"5"),
        )
        open_route = respx.post(OPEN_QUERY_URL).mock(
            return_value=httpx.Response(401, text="Unauthorized"),
        )
        client = _make_client()
        session = Session(
            client=client,
            user_email="test@example.com",
            token_expiration="N/A",
        )

        result = session.runQuery(_simple_clause(), type=QueryType.COUNT)

        assert isinstance(result, CountResult)
        assert result.value == 5
        assert auth.call_count == 1
        assert open_route.call_count == 0


class TestBuildQueryBodyGenomic:
    def test_includes_genomic_filters(self):
        from picsure._services.query_build import buildGenomicFilter, buildQuery
        from picsure._services.query_run import build_query_body

        gf = buildGenomicFilter("Gene_with_variant", values=["BRCA1"])
        q = buildQuery(genomicFilters=gf, includeConcepts=["\\bmi\\"])
        body = build_query_body(q, "COUNT")
        assert body["query"]["genomicFilters"] == [
            {"key": "Gene_with_variant", "values": ["BRCA1"]}
        ]

    def test_no_genomic_filters_is_empty(self):
        from picsure._services.query_build import buildClause
        from picsure._services.query_run import build_query_body

        c = buildClause("\\path\\", type=PhenotypicFilterType.FILTER, categories="X")
        body = build_query_body(c, "COUNT")
        assert body["query"]["genomicFilters"] == []

    def test_genomic_filters_do_not_affect_select(self):
        from picsure._services.query_build import buildGenomicFilter, buildQuery
        from picsure._services.query_run import build_query_body

        gf = buildGenomicFilter("Gene_with_variant", values=["BRCA1"])
        q = buildQuery(genomicFilters=gf, includeConcepts=["\\bmi\\"])
        body = build_query_body(q, "DATAFRAME")
        assert body["query"]["select"] == [*GLOBAL_VARIABLES, "\\bmi\\"]


class TestBuildQueryBodyGlobalVariables:
    """Participant-level results carry the global variables, as UI exports do."""

    @pytest.mark.parametrize(
        "result_type", ["DATAFRAME", "DATAFRAME_TIMESERIES", "DATAFRAME_PFB"]
    )
    def test_participant_level_results_select_them_first(self, result_type):
        body = build_query_body(_simple_clause(), result_type)
        assert body["query"]["select"] == [*GLOBAL_VARIABLES, "\\phs1\\sex\\"]

    @pytest.mark.parametrize("result_type", ["COUNT", "CROSS_COUNT"])
    def test_counts_do_not_select_them(self, result_type):
        body = build_query_body(_simple_clause(), result_type)
        assert body["query"]["select"] == ["\\phs1\\sex\\"]

    def test_a_global_variable_the_query_selects_is_not_repeated(self):
        q = Query(includeConcepts=("\\bmi\\", "\\_source_subject_id\\"))
        body = build_query_body(q, "DATAFRAME")
        assert body["query"]["select"] == [*GLOBAL_VARIABLES, "\\bmi\\"]


class TestBuildQueryBodySample:
    def test_body_includes_sample_when_set(self):
        from picsure._services.query_build import buildQuery
        from picsure._services.query_run import build_query_body

        q = buildQuery(includeConcepts=["\\bmi\\"], sample=True)
        body = build_query_body(q, "DATAFRAME")
        assert body["query"]["sample"] is True

    def test_body_omits_sample_by_default(self):
        from picsure._services.query_build import buildClause, buildQuery
        from picsure._services.query_run import build_query_body

        clause = buildClause(
            "\\path\\", type=PhenotypicFilterType.FILTER, categories="X"
        )
        expected = (
            '{"query": {"select": ["\\\\_consents\\\\", "\\\\_source_subject_id\\\\", '
            '"\\\\_source_sample_id\\\\", "\\\\path\\\\"], "phenotypicClause": '
            '{"phenotypicFilterType": "FILTER", "conceptPath": "\\\\path\\\\", '
            '"not": false, "values": ["X"]}, "genomicFilters": [], '
            '"expectedResultType": "DATAFRAME", "picsureId": null, "id": null}}'
        )
        for query in (clause, buildQuery(phenotypicFilter=clause)):
            body = build_query_body(query, "DATAFRAME")
            assert "sample" not in body["query"]
            assert json.dumps(body) == expected

    @respx.mock
    def test_run_query_sends_sample(self):
        from picsure._services.query_build import buildQuery

        submit = respx.post(SUBMIT_URL).mock(
            return_value=httpx.Response(200, json={"picsureResultId": QUERY_ID})
        )
        respx.get(STATUS_URL).mock(
            return_value=httpx.Response(200, json={"status": "AVAILABLE"})
        )
        respx.get(RESULT_URL).mock(
            return_value=httpx.Response(200, content=b"Patient ID,bmi\n1,20\n")
        )

        q = buildQuery(includeConcepts=["\\bmi\\"], sample=True)
        with patch(SLEEP):
            run_query(_make_client(), q, "participant", backend="auth")

        sent = json.loads(submit.calls[0].request.content)
        assert sent["query"]["sample"] is True

    @respx.mock
    def test_run_query_sends_sample_with_a_timestamp_submit(self):
        from picsure._services.query_build import buildQuery

        submit, _, _ = _mock_async_result(b"id,date,val\n1,2024-01-01,120\n")

        q = buildQuery(includeConcepts=["\\bmi\\"], sample=True)
        run_query(_make_client(), q, "timestamp", backend="auth")

        assert _request_bodies(submit) == [
            {
                "query": {
                    "select": [*GLOBAL_VARIABLES, "\\bmi\\"],
                    "phenotypicClause": None,
                    "genomicFilters": [],
                    "expectedResultType": "DATAFRAME_TIMESERIES",
                    "picsureId": None,
                    "id": None,
                    "sample": True,
                }
            }
        ]

    @respx.mock
    @pytest.mark.parametrize(
        ("query_type", "result_type"),
        [("participant", "DATAFRAME"), ("timestamp", "DATAFRAME_TIMESERIES")],
    )
    def test_run_query_without_sample_submits_exactly_the_body_it_always_did(
        self, query_type, result_type
    ):
        from picsure._services.query_build import buildQuery

        submit, _, _ = _mock_async_result(b"id,date,val\n1,2024-01-01,120\n")

        q = buildQuery(phenotypicFilter=_simple_clause(), includeConcepts=["\\bmi\\"])
        run_query(_make_client(), q, query_type, backend="auth")

        assert submit.call_count == 1
        assert submit.calls[0].request.content == (
            b'{"query":{"select":["\\\\_consents\\\\","\\\\_source_subject_id\\\\",'
            b'"\\\\_source_sample_id\\\\","\\\\bmi\\\\","\\\\phs1\\\\sex\\\\"],'
            b'"phenotypicClause":{"phenotypicFilterType":"FILTER",'
            b'"conceptPath":"\\\\phs1\\\\sex\\\\","not":false,"values":["Male"]},'
            b'"genomicFilters":[],"expectedResultType":"' + result_type.encode() + b'",'
            b'"picsureId":null,"id":null}}'
        )

    @respx.mock
    def test_a_count_without_sample_submits_exactly_the_body_it_always_did(self):
        from picsure._services.query_build import buildQuery

        sync = respx.post(QUERY_URL).mock(
            return_value=httpx.Response(200, content=b"42")
        )

        q = buildQuery(phenotypicFilter=_simple_clause())
        run_query(_make_client(), q, "count", backend="auth")

        assert _request_bodies(sync) == [
            {
                "query": {
                    "select": ["\\phs1\\sex\\"],
                    "phenotypicClause": {
                        "phenotypicFilterType": "FILTER",
                        "conceptPath": "\\phs1\\sex\\",
                        "not": False,
                        "values": ["Male"],
                    },
                    "genomicFilters": [],
                    "expectedResultType": "COUNT",
                    "picsureId": None,
                    "id": None,
                }
            }
        ]


class TestVariantResultParsing:
    def test_resolve_new_query_types(self):
        from picsure._services.query_run import _resolve_query_type

        assert _resolve_query_type("variant_count") == "VARIANT_COUNT_FOR_QUERY"
        assert _resolve_query_type("variant_list") == "VARIANT_LIST_FOR_QUERY"
        assert _resolve_query_type(QueryType.VCF_EXCERPT) == "VCF_EXCERPT"
        assert (
            _resolve_query_type(QueryType.AGGREGATE_VCF_EXCERPT)
            == "AGGREGATE_VCF_EXCERPT"
        )

    def test_parse_variant_count_exact(self):
        from picsure._services.query_run import _parse_variant_count

        result = _parse_variant_count(b"123")
        assert isinstance(result, CountResult)
        assert result.value == 123
        assert result.margin is None
        assert result.cap is None

    def test_parse_variant_count_noisy(self):
        # If the server obfuscates the count, it is represented faithfully
        # rather than raising on int().
        from picsure._services.query_run import _parse_variant_count

        result = _parse_variant_count("11309 ±3".encode())
        assert result.value == 11309
        assert result.margin == 3

    def test_parse_variant_count_suppressed(self):
        from picsure._services.query_run import _parse_variant_count

        result = _parse_variant_count(b"< 10")
        assert result.value is None
        assert result.cap == 10

    def test_parse_variant_count_not_allowed(self):
        from picsure._services.query_run import _parse_variant_count

        with pytest.raises(PicSureQueryError):
            _parse_variant_count(b"VARIANT_COUNT_FOR_QUERY query type not allowed")

    def test_parse_variant_count_garbage_raises(self):
        from picsure._services.query_run import _parse_variant_count

        with pytest.raises(PicSureQueryError):
            _parse_variant_count(b"not a count")

    def test_parse_variant_list(self):
        from picsure._services.query_run import _parse_variant_list

        # Real variant specs are 6 comma-separated fields
        # (chromosome,offset,ref,alt,gene,consequence) joined with ", ".
        # The internal commas must NOT split the spec apart.
        raw = b"[7,100000,A,T,CHD8,missense_variant, 8,200000,G,C,GENE2,stop_gained]"
        assert _parse_variant_list(raw) == [
            "7,100000,A,T,CHD8,missense_variant",
            "8,200000,G,C,GENE2,stop_gained",
        ]

    def test_parse_variant_list_single_spec(self):
        from picsure._services.query_run import _parse_variant_list

        # A single spec has no ", " separator; it must come back intact.
        raw = b"[7,100000,A,T,CHD8,missense_variant]"
        assert _parse_variant_list(raw) == ["7,100000,A,T,CHD8,missense_variant"]

    def test_parse_variant_list_empty(self):
        from picsure._services.query_run import _parse_variant_list

        assert _parse_variant_list(b"[]") == []

    def test_parse_vcf_excerpt(self):
        from picsure._services.query_run import _parse_vcf_excerpt

        raw = b"CHROM\tPOSITION\tREF\tALT\n1\t100\tA\tT\n"
        df = _parse_vcf_excerpt(raw)
        assert list(df.columns) == ["CHROM", "POSITION", "REF", "ALT"]
        assert len(df) == 1

    def test_parse_vcf_excerpt_no_variants(self):
        from picsure._services.query_run import _parse_vcf_excerpt

        df = _parse_vcf_excerpt(b"No Variants Found\n")
        assert df.empty

    def test_parse_vcf_excerpt_not_allowed(self):
        from picsure._services.query_run import _parse_vcf_excerpt

        with pytest.raises(PicSureQueryError):
            _parse_vcf_excerpt(b"VCF_EXCERPT query type not allowed")

    def test_empty_body_reports_unsupported_deployment(self):
        # BDC returns HTTP 200 with an empty body for variant result types it
        # does not serve. Surface that as a clear "not available on this
        # deployment" error rather than a confusing parse failure (or, for
        # VCF, a silently-empty DataFrame).
        from picsure._services.query_run import (
            _parse_variant_count,
            _parse_variant_list,
            _parse_vcf_excerpt,
        )

        for parser in (_parse_variant_count, _parse_variant_list, _parse_vcf_excerpt):
            with pytest.raises(PicSureQueryError, match="not available on this"):
                parser(b"")

    @respx.mock
    def test_variant_500_reports_unsupported_deployment(self):
        # BDC's backend returns HTTP 500 for variant result types it does not
        # serve yet. Surface that as the same clear "not available" error as the
        # empty-200 case, not the generic "temporarily unavailable".
        respx.post(QUERY_URL).mock(
            return_value=httpx.Response(500, text="ri_error 500")
        )
        with pytest.raises(PicSureQueryError, match="not available on this"):
            run_query(_make_client(), _simple_clause(), "variant_count", backend="auth")

    @respx.mock
    def test_nonvariant_500_stays_temporarily_unavailable(self):
        # A 5xx on a normal (non-variant) query is still a transient-style
        # outage, not an unsupported feature.
        respx.post(QUERY_URL).mock(return_value=httpx.Response(500, text="boom"))
        with pytest.raises(PicSureConnectionError, match="temporarily unavailable"):
            run_query(_make_client(), _simple_clause(), "count", backend="auth")


VARIANT_COUNT_LIVE = b'{"count":1,"message":"Query ran successfully"}'
VARIANT_COUNT_NO_FILTERS_LIVE = (
    b'{"count":"0","message":"No variant filters were supplied, so no query was run."}'
)
VARIANT_LIST_NOT_ALLOWED_LIVE = b"VARIANT_LIST query type not allowed"
VCF_EXCERPT_NOT_ALLOWED_LIVE = b"VCF_EXCERPT query type not allowed"
AGGREGATE_VCF_NOT_ALLOWED_LIVE = b"AGGREGATE_VCF_EXCERPT query type not allowed"


def _genomic_query() -> Query:
    return Query(
        phenotypicFilter=None,
        includeConcepts=(),
        genomicFilters=(
            GenomicFilter(key="Gene_with_variant", values=("CONSENTQA902_1",)),
        ),
    )


class TestRunQueryVariantCountEndToEnd:
    """Drive VARIANT_COUNT through ``run_query``.

    The server answers with a JSON object, which the old parser rejected
    because it expected a bare count string. Reproduced live before the fix.
    The ``*_LIVE`` bodies were captured from a local all-in-one stack with
    genomic data loaded on 2026-09-10. VARIANT_COUNT is the only variant type
    that deployment serves; the other three answer with the
    "query type not allowed" body, so their success shapes are unit-tested
    only.
    """

    @respx.mock
    def test_parses_the_live_json_body(self):
        respx.post(QUERY_URL).mock(
            return_value=httpx.Response(
                200,
                content=VARIANT_COUNT_LIVE,
                headers={"content-type": "application/json"},
            )
        )
        result = run_query(
            _make_client(), _genomic_query(), "variant_count", backend="auth"
        )
        assert isinstance(result, CountResult)
        assert result.value == 1
        assert result.margin is None
        assert result.cap is None
        assert result.obfuscated is False

    @respx.mock
    def test_raw_preserves_the_whole_body_including_message(self):
        """The server's message survives because ``raw`` keeps the whole body."""
        respx.post(QUERY_URL).mock(
            return_value=httpx.Response(200, content=VARIANT_COUNT_LIVE)
        )
        result = run_query(
            _make_client(), _genomic_query(), "variant_count", backend="auth"
        )
        assert result.raw == VARIANT_COUNT_LIVE.decode()
        assert "Query ran successfully" in result.raw

    @respx.mock
    def test_sends_the_expected_request_body(self):
        route = respx.post(QUERY_URL).mock(
            return_value=httpx.Response(200, content=VARIANT_COUNT_LIVE)
        )
        run_query(_make_client(), _genomic_query(), "variant_count", backend="auth")

        import json

        body = json.loads(route.calls[0].request.content)
        query = body["query"]
        assert query["expectedResultType"] == "VARIANT_COUNT_FOR_QUERY"
        assert query["genomicFilters"] == [
            {"key": "Gene_with_variant", "values": ["CONSENTQA902_1"]}
        ]
        assert query["phenotypicClause"] is None
        assert query["select"] == []
        assert "resourceUUID" not in body

    @respx.mock
    def test_accepts_a_string_count(self):
        """Some responses send ``count`` as a JSON string."""
        respx.post(QUERY_URL).mock(
            return_value=httpx.Response(200, content=b'{"count":"7"}')
        )
        result = run_query(
            _make_client(), _genomic_query(), "variant_count", backend="auth"
        )
        assert result.value == 7

    @respx.mock
    def test_string_count_keeps_obfuscation_metadata(self):
        respx.post(QUERY_URL).mock(
            return_value=httpx.Response(200, content='{"count":"11309 ±3"}'.encode())
        )
        result = run_query(
            _make_client(), _genomic_query(), "variant_count", backend="auth"
        )
        assert result.value == 11309
        assert result.margin == 3
        assert result.obfuscated is True

    @respx.mock
    def test_suppressed_string_count(self):
        respx.post(QUERY_URL).mock(
            return_value=httpx.Response(200, content=b'{"count":"< 10"}')
        )
        result = run_query(
            _make_client(), _genomic_query(), "variant_count", backend="auth"
        )
        assert result.value is None
        assert result.cap == 10
        assert result.obfuscated is True

    @respx.mock
    def test_bare_numeric_body_still_accepted(self):
        """A bare count string still parses, for deployments that send one."""
        respx.post(QUERY_URL).mock(return_value=httpx.Response(200, content=b"42"))
        result = run_query(
            _make_client(), _genomic_query(), "variant_count", backend="auth"
        )
        assert result.value == 42
        assert result.raw == "42"

    @respx.mock
    def test_empty_body_names_the_request(self):
        respx.post(QUERY_URL).mock(return_value=httpx.Response(200, content=b""))
        with pytest.raises(PicSureQueryError) as exc_info:
            run_query(_make_client(), _genomic_query(), "variant_count", backend="auth")

        message = str(exc_info.value)
        assert "returned an empty body where a variant count was expected" in message
        assert "HTTP 200" not in message
        assert "genomic filter keys 'Gene_with_variant'" in message
        assert "not available on this PIC-SURE deployment" in message

    @respx.mock
    def test_no_variant_filters_message_raises_instead_of_reporting_zero(self):
        """Live shape for a variant count with no genomic filter.

        Returning CountResult(value=0) would read as no matching variants
        when the server never ran a query at all.
        """
        respx.post(QUERY_URL).mock(
            return_value=httpx.Response(200, content=VARIANT_COUNT_NO_FILTERS_LIVE)
        )
        with pytest.raises(PicSureQueryError) as exc_info:
            run_query(_make_client(), _simple_clause(), "variant_count", backend="auth")

        message = str(exc_info.value)
        assert "at least one genomic filter" in message
        assert "buildGenomicFilter" in message

    @respx.mock
    def test_negative_count_is_rejected(self):
        respx.post(QUERY_URL).mock(
            return_value=httpx.Response(200, content=b'{"count":-1,"message":"x"}')
        )
        with pytest.raises(PicSureQueryError, match="non-negative"):
            run_query(_make_client(), _genomic_query(), "variant_count", backend="auth")

    @respx.mock
    def test_json_object_without_a_count_raises(self):
        respx.post(QUERY_URL).mock(
            return_value=httpx.Response(200, content=b'{"message":"hi"}')
        )
        with pytest.raises(PicSureQueryError, match="'count' field"):
            run_query(_make_client(), _genomic_query(), "variant_count", backend="auth")

    @respx.mock
    def test_json_object_with_a_boolean_count_raises(self):
        respx.post(QUERY_URL).mock(
            return_value=httpx.Response(200, content=b'{"count":true}')
        )
        with pytest.raises(PicSureQueryError, match="'count' field"):
            run_query(_make_client(), _genomic_query(), "variant_count", backend="auth")

    @respx.mock
    def test_json_object_with_a_non_scalar_count_raises(self):
        respx.post(QUERY_URL).mock(
            return_value=httpx.Response(200, content=b'{"count":[1,2]}')
        )
        with pytest.raises(PicSureQueryError, match="number or a count string"):
            run_query(_make_client(), _genomic_query(), "variant_count", backend="auth")

    @respx.mock
    def test_garbage_body_still_raises(self):
        respx.post(QUERY_URL).mock(
            return_value=httpx.Response(200, content=b"not a count")
        )
        with pytest.raises(PicSureQueryError, match="Expected a count"):
            run_query(_make_client(), _genomic_query(), "variant_count", backend="auth")

    @respx.mock
    def test_disabled_result_type_body_raises(self):
        respx.post(QUERY_URL).mock(
            return_value=httpx.Response(
                200, content=b"VARIANT_COUNT_FOR_QUERY query type not allowed"
            )
        )
        with pytest.raises(PicSureQueryError, match="may be disabled"):
            run_query(_make_client(), _genomic_query(), "variant_count", backend="auth")


class TestRunQueryVariantListEndToEnd:
    """Drive VARIANT_LIST through ``run_query``.

    Disabled on the verified deployment, so the "not allowed" body is the
    live shape and the success shape is unit-tested only.
    """

    @respx.mock
    def test_sends_the_expected_request_body(self):
        route = respx.post(QUERY_URL).mock(
            return_value=httpx.Response(200, content=b"[]")
        )
        run_query(_make_client(), _genomic_query(), "variant_list", backend="auth")

        import json

        query = json.loads(route.calls[0].request.content)["query"]
        assert query["expectedResultType"] == "VARIANT_LIST_FOR_QUERY"
        assert query["genomicFilters"] == [
            {"key": "Gene_with_variant", "values": ["CONSENTQA902_1"]}
        ]

    @respx.mock
    def test_parses_a_multi_spec_list(self):
        body = b"[7,100000,A,T,CHD8,missense_variant, 7,100001,C,G,CHD8,stop_gained]"
        respx.post(QUERY_URL).mock(return_value=httpx.Response(200, content=body))
        result = run_query(
            _make_client(), _genomic_query(), "variant_list", backend="auth"
        )
        assert result == [
            "7,100000,A,T,CHD8,missense_variant",
            "7,100001,C,G,CHD8,stop_gained",
        ]

    @respx.mock
    def test_parses_an_empty_list(self):
        respx.post(QUERY_URL).mock(return_value=httpx.Response(200, content=b"[]"))
        result = run_query(
            _make_client(), _genomic_query(), "variant_list", backend="auth"
        )
        assert result == []

    @respx.mock
    def test_live_disabled_body_raises(self):
        respx.post(QUERY_URL).mock(
            return_value=httpx.Response(200, content=VARIANT_LIST_NOT_ALLOWED_LIVE)
        )
        with pytest.raises(PicSureQueryError, match="may be disabled"):
            run_query(_make_client(), _genomic_query(), "variant_list", backend="auth")

    @respx.mock
    def test_unbracketed_body_raises(self):
        respx.post(QUERY_URL).mock(
            return_value=httpx.Response(200, content=b"7,100000,A,T")
        )
        with pytest.raises(PicSureQueryError, match="bracketed variant list"):
            run_query(_make_client(), _genomic_query(), "variant_list", backend="auth")


class TestRunQueryVcfExcerptEndToEnd:
    """Drive both VCF excerpt types through ``run_query``.

    Both are disabled on the verified deployment, so their success shapes
    are unit-tested only; the "not allowed" bodies are the live ones.
    """

    @pytest.mark.parametrize(
        ("query_type", "expected_result_type"),
        [
            ("vcf_excerpt", "VCF_EXCERPT"),
            ("aggregate_vcf_excerpt", "AGGREGATE_VCF_EXCERPT"),
        ],
    )
    @respx.mock
    def test_sends_the_expected_request_body(self, query_type, expected_result_type):
        route = respx.post(QUERY_URL).mock(
            return_value=httpx.Response(200, content=b"CHROM\tPOS\n7\t100000\n")
        )
        run_query(_make_client(), _genomic_query(), query_type, backend="auth")

        import json

        query = json.loads(route.calls[0].request.content)["query"]
        assert query["expectedResultType"] == expected_result_type
        assert query["genomicFilters"] == [
            {"key": "Gene_with_variant", "values": ["CONSENTQA902_1"]}
        ]

    @pytest.mark.parametrize("query_type", ["vcf_excerpt", "aggregate_vcf_excerpt"])
    @respx.mock
    def test_parses_the_tab_separated_body(self, query_type):
        body = b"CHROM\tPOS\tREF\tALT\n7\t100000\tA\tT\n7\t100001\tC\tG\n"
        respx.post(QUERY_URL).mock(return_value=httpx.Response(200, content=body))
        df = run_query(_make_client(), _genomic_query(), query_type, backend="auth")
        assert list(df.columns) == ["CHROM", "POS", "REF", "ALT"]
        assert len(df) == 2
        assert df["POS"].tolist() == [100000, 100001]

    @pytest.mark.parametrize("query_type", ["vcf_excerpt", "aggregate_vcf_excerpt"])
    @respx.mock
    def test_no_variants_sentinel_is_an_empty_frame(self, query_type):
        respx.post(QUERY_URL).mock(
            return_value=httpx.Response(200, content=b"No Variants Found\n")
        )
        df = run_query(_make_client(), _genomic_query(), query_type, backend="auth")
        assert df.empty

    @pytest.mark.parametrize(
        ("query_type", "body"),
        [
            ("vcf_excerpt", VCF_EXCERPT_NOT_ALLOWED_LIVE),
            ("aggregate_vcf_excerpt", AGGREGATE_VCF_NOT_ALLOWED_LIVE),
        ],
    )
    @respx.mock
    def test_live_disabled_body_raises(self, query_type, body):
        respx.post(QUERY_URL).mock(return_value=httpx.Response(200, content=body))
        with pytest.raises(PicSureQueryError, match="may be disabled"):
            run_query(_make_client(), _genomic_query(), query_type, backend="auth")


class TestVariantParserDefensiveBranches:
    """Branches reachable only from a malformed body."""

    def test_clause_concept_paths_ignores_a_non_list_subquery(self):
        from picsure._services.query_run import _clause_concept_paths

        assert _clause_concept_paths({"phenotypicClauses": "not-a-list"}) == []
        assert _clause_concept_paths({"operator": "AND"}) == []
        assert _clause_concept_paths("not-a-dict") == []

    def test_empty_count_message_without_context(self):
        from picsure._services.query_run import _empty_count_message

        message = _empty_count_message(None)
        assert "empty body" in message
        assert "  " not in message

    def test_no_variant_filters_message_without_context(self):
        from picsure._services.query_run import _parse_variant_count

        with pytest.raises(PicSureQueryError, match="at least one genomic filter"):
            _parse_variant_count(VARIANT_COUNT_NO_FILTERS_LIVE)

    def test_vcf_excerpt_undecodable_body_raises(self):
        from picsure._services.query_run import _parse_vcf_excerpt

        with pytest.raises(PicSureQueryError, match="malformed VCF excerpt"):
            _parse_vcf_excerpt(b"\xff\xfe\x00bad")

    def test_vcf_excerpt_unparsable_table_raises(self):
        from picsure._services.query_run import _parse_vcf_excerpt

        ragged_rows = b'CHROM\tPOS\n7\t100000\n"unclosed\tquote\t\t\t\n'
        with pytest.raises(PicSureQueryError, match="malformed VCF excerpt"):
            _parse_vcf_excerpt(ragged_rows)


class TestUndecodableBodyStaysInTheErrorHierarchy:
    """A body that is not UTF-8 must not leak a raw UnicodeDecodeError.

    UnicodeDecodeError is a ValueError, so it walks straight through a
    caller's ``except PicSureError``. Every parser that decodes a body goes
    through one helper that raises PicSureQueryError instead.
    """

    UNDECODABLE = b"\xff\xfe\x00count"

    @pytest.mark.parametrize(
        ("query_type", "expected"),
        [
            ("count", "malformed count response"),
            ("cross_count", "malformed cross-count response"),
            ("variant_count", "malformed variant-count response"),
            ("variant_list", "malformed variant-list response"),
            ("vcf_excerpt", "malformed VCF excerpt"),
        ],
    )
    @respx.mock
    def test_each_result_type_raises_a_query_error(self, query_type, expected):
        respx.post(QUERY_URL).mock(
            return_value=httpx.Response(200, content=self.UNDECODABLE)
        )

        with pytest.raises(PicSureQueryError, match=expected) as excinfo:
            run_query(_make_client(), _genomic_query(), query_type, backend="auth")

        assert isinstance(excinfo.value, PicSureError)
        assert not isinstance(excinfo.value, UnicodeDecodeError)

    @respx.mock
    def test_the_message_quotes_the_leading_bytes(self):
        respx.post(QUERY_URL).mock(
            return_value=httpx.Response(200, content=self.UNDECODABLE)
        )

        with pytest.raises(PicSureQueryError) as excinfo:
            run_query(_make_client(), _genomic_query(), "count", backend="auth")

        assert repr(self.UNDECODABLE) in str(excinfo.value)


def test_cross_count_negative_value_is_rejected():
    from picsure._services.query_run import _parse_cross_count

    with pytest.raises(PicSureQueryError, match="non-negative"):
        _parse_cross_count(b'{"\\\\a\\\\": -1}')


class TestDataframeQueriesStreamToDisk:
    """Participant and timestamp results are streamed, not buffered.

    The buffered path held the whole CSV in memory before handing it to
    pandas, so peak usage was the raw bytes plus the frame, enough to
    kill a notebook kernel on a large cohort, silently.
    """

    @staticmethod
    def _spy_on_streaming(monkeypatch) -> list[Path]:
        """Record the target each streamed download is written to."""
        targets: list[Path] = []
        real = PicSureClient.get_raw_to_file

        def spy(self, path, target, **kwargs):
            targets.append(Path(target))
            return real(self, path, target, **kwargs)

        monkeypatch.setattr(PicSureClient, "get_raw_to_file", spy)
        return targets

    @staticmethod
    def _forbid_buffering(monkeypatch) -> None:
        def fail(self, path, body=None):
            raise AssertionError("post_raw buffers the whole body in memory")

        monkeypatch.setattr(PicSureClient, "post_raw", fail)

    @respx.mock
    @pytest.mark.parametrize("query_type", ["participant", "timestamp"])
    def test_the_result_is_streamed_rather_than_buffered(self, query_type, monkeypatch):
        csv = b"patient_id,age\nP001,42\nP002,51\n"
        _mock_async_result(csv)
        targets = self._spy_on_streaming(monkeypatch)
        self._forbid_buffering(monkeypatch)

        df = run_query(_make_client(), _simple_clause(), query_type, backend="auth")

        assert len(targets) == 1
        assert len(df) == 2

    @respx.mock
    def test_a_count_query_is_still_fetched_in_one_piece(self, monkeypatch):
        """Small bodies gain nothing from streaming and keep the buffered path."""
        respx.post(QUERY_URL).mock(return_value=httpx.Response(200, content=b"7"))
        targets = self._spy_on_streaming(monkeypatch)

        result = run_query(_make_client(), _simple_clause(), "count", backend="auth")

        assert targets == []
        assert result.value == 7

    @respx.mock
    def test_the_temporary_file_is_removed_after_a_successful_parse(self, monkeypatch):
        csv = b"patient_id,age\nP001,42\n"
        _mock_async_result(csv)
        targets = self._spy_on_streaming(monkeypatch)

        run_query(_make_client(), _simple_clause(), "participant", backend="auth")

        assert not targets[0].exists()
        assert not targets[0].parent.exists()

    @respx.mock
    def test_the_temporary_file_is_removed_when_the_download_fails(self, monkeypatch):
        respx.post(SUBMIT_URL).mock(return_value=_submit_ok())
        respx.get(STATUS_URL).mock(return_value=_status("AVAILABLE"))
        respx.get(RESULT_URL).mock(return_value=httpx.Response(500, text="boom"))
        targets = self._spy_on_streaming(monkeypatch)

        with pytest.raises(PicSureServerError):
            run_query(_make_client(), _simple_clause(), "participant", backend="auth")

        assert not targets[0].parent.exists()

    @respx.mock
    def test_the_temporary_file_is_removed_when_the_parse_fails(self, monkeypatch):
        _mock_async_result(b"a,b,c\n1,2,3\n4,5,6,7,8\n")
        targets = self._spy_on_streaming(monkeypatch)

        with pytest.raises(PicSureQueryError, match="malformed CSV"):
            run_query(_make_client(), _simple_clause(), "participant", backend="auth")

        assert not targets[0].exists()
        assert not targets[0].parent.exists()

    @respx.mock
    @pytest.mark.parametrize(
        ("method", "failing_url"),
        [("POST", SUBMIT_URL), ("GET", STATUS_URL), ("GET", RESULT_URL)],
    )
    def test_a_transport_failure_is_still_translated(self, method, failing_url, clock):
        """A refused poll is retried until the budget passes, so the clock is faked."""
        _mock_async_result(b"patient_id\nP001\n")
        respx.route(method=method, url=failing_url).mock(
            side_effect=httpx.ConnectError("refused")
        )

        with pytest.raises(PicSureConnectionError, match="refused"):
            run_query(_make_client(), _simple_clause(), "participant", backend="auth")

    @respx.mock
    def test_a_local_disk_failure_is_a_connection_error(self, monkeypatch):
        csv = b"patient_id,age\nP001,42\n"
        _mock_async_result(csv)

        def full_disk(self, path, target, **kwargs):
            raise OSError(28, "No space left on device")

        monkeypatch.setattr(PicSureClient, "get_raw_to_file", full_disk)

        with pytest.raises(PicSureConnectionError, match="No space left") as info:
            run_query(_make_client(), _simple_clause(), "participant", backend="auth")

        assert isinstance(info.value.__cause__, OSError)

    @respx.mock
    def test_a_missing_temporary_directory_is_a_connection_error(
        self, monkeypatch, tmp_path
    ):
        import tempfile

        csv = b"patient_id,age\nP001,42\n"
        _mock_async_result(csv)
        monkeypatch.setattr(tempfile, "tempdir", str(tmp_path / "gone"))

        with pytest.raises(PicSureConnectionError, match="local disk"):
            run_query(_make_client(), _simple_clause(), "participant", backend="auth")

    @respx.mock
    def test_a_local_disk_failure_is_caught_as_picsure_error(self, monkeypatch):
        csv = b"patient_id,age\nP001,42\n"
        _mock_async_result(csv)

        def full_disk(self, path, target, **kwargs):
            raise OSError(28, "No space left on device")

        monkeypatch.setattr(PicSureClient, "get_raw_to_file", full_disk)

        with pytest.raises(PicSureError):
            run_query(_make_client(), _simple_clause(), "participant", backend="auth")

    @respx.mock
    def test_a_body_larger_than_one_read_chunk_round_trips(self):
        rows = b"".join(f"P{i:06d},{i}\n".encode() for i in range(20000))
        _mock_async_result(b"patient_id,n\n" + rows)

        df = run_query(_make_client(), _simple_clause(), "participant", backend="auth")

        assert len(df) == 20000
        assert list(df.columns) == ["patient_id", "n"]
