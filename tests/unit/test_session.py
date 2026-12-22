import json
from unittest.mock import MagicMock

import httpx
import pandas as pd
import pytest
import respx

import picsure
from picsure._models.clause import Clause, PhenotypicFilterType
from picsure._models.session import Session
from picsure._services._hpds_paths import query_metadata_path, query_prefix
from picsure._services.query_run import GLOBAL_VARIABLES
from picsure._services.search import (
    _CONCEPTS_PATH,
    _DEFAULT_PAGE_SIZE,
    _FACETS_PATH,
)
from picsure._transport.client import PicSureClient
from picsure.errors import PicSureValidationError


class _GenomicFakeClient:
    """Minimal client stub: records the last GET path, returns canned JSON."""

    def __init__(self, response=None):
        self._response = response or {"results": ["BRCA1"], "page": 1, "total": 1}
        self.last_path = None

    def get_json(self, path):
        self.last_path = path
        return self._response

    def close(self):
        pass


def _make_genomic_session(supports_genomic, client=None):
    return Session(
        client=client or _GenomicFakeClient(),
        user_email="u",
        token_expiration="N/A",
        supports_genomic=supports_genomic,
    )


def test_require_genomic_raises_when_unsupported():
    s = _make_genomic_session(False)
    with pytest.raises(PicSureValidationError, match="authorized platform"):
        s._require_genomic()


def test_require_genomic_passes_when_supported():
    s = _make_genomic_session(True)
    assert s._require_genomic() is None


def test_runquery_gated_when_genomic_on_open_session():
    s = _make_genomic_session(False)
    q = picsure.buildQuery(
        genomicFilters=picsure.buildGenomicFilter("Gene_with_variant", values=["BRCA1"])
    )
    with pytest.raises(PicSureValidationError, match="authorized platform"):
        s.runQuery(q, type="count")


def test_runquery_genomic_allowed_when_supported(monkeypatch):
    import picsure._services.query_run as qr

    monkeypatch.setattr(qr, "run_query", lambda *a, **k: "OK")
    s = _make_genomic_session(True)
    q = picsure.buildQuery(
        genomicFilters=picsure.buildGenomicFilter("Gene_with_variant", values=["BRCA1"])
    )
    assert s.runQuery(q, type="count") == "OK"


def test_runquery_nongenomic_unaffected_on_open_session(monkeypatch):
    import picsure._services.query_run as qr

    monkeypatch.setattr(qr, "run_query", lambda *a, **k: "OK")
    s = _make_genomic_session(False)
    clause = picsure.buildClause(
        "\\sex\\", type=picsure.PhenotypicFilterType.FILTER, categories="Male"
    )
    assert s.runQuery(clause, type="count") == "OK"


def test_search_genomic_values_gated_on_open_session():
    s = _make_genomic_session(False)
    with pytest.raises(PicSureValidationError, match="authorized platform"):
        s.searchGenomicValues("Gene_with_variant")


def test_search_genomic_values_authorized_delegates():
    client = _GenomicFakeClient({"results": ["BRCA1", "BRCA2"], "page": 1, "total": 2})
    s = _make_genomic_session(True, client)
    df = s.searchGenomicValues("Gene_with_variant", query="BRCA", size=10)
    assert df["value"].tolist() == ["BRCA1", "BRCA2"]
    assert "genomicConceptPath=Gene_with_variant" in client.last_path
    assert "size=10" in client.last_path


def _make_session(
    email: str = "user@example.com",
    expiration: str = "2026-06-15T00:00:00Z",
) -> Session:
    client = MagicMock()
    return Session(
        client=client,
        user_email=email,
        token_expiration=expiration,
    )


class TestSession:
    def test_consents_default_to_empty(self):
        session = _make_session()
        assert session.consents == []

    def test_session_id_exposed(self):
        client = MagicMock()
        session = Session(
            client=client,
            user_email="u@e.com",
            token_expiration="",
            session_id="sess-abc-123",
        )
        assert session.session_id == "sess-abc-123"

    def test_session_id_defaults_to_empty(self):
        session = _make_session()
        assert session.session_id == ""

    def test_consents_property_returns_copy(self):
        client = MagicMock()
        session = Session(
            client=client,
            user_email="u@e.com",
            token_expiration="",
            consents=["phs000007.c1"],
        )
        session.consents.append("phs999999.c9")
        assert session.consents == ["phs000007.c1"]


class TestSessionIdentity:
    """The connected account and the token deadline, without the token."""

    def test_user_email_is_readable(self):
        session = _make_session(email="researcher@university.edu")

        assert session.user_email == "researcher@university.edu"

    def test_token_expiration_is_readable(self):
        session = _make_session(expiration="2026-06-15T00:00:00Z")

        assert session.token_expiration == "2026-06-15T00:00:00Z"

    def test_anonymous_session_reports_no_expiry(self):
        session = _make_session(email="anonymous", expiration="N/A")

        assert session.user_email == "anonymous"
        assert session.token_expiration == "N/A"

    def test_user_email_is_read_only(self):
        session = _make_session()

        with pytest.raises(AttributeError):
            session.user_email = "someone@else.example"

    def test_token_expiration_is_read_only(self):
        session = _make_session()

        with pytest.raises(AttributeError):
            session.token_expiration = "2099-01-01T00:00:00Z"

    def test_neither_property_exposes_the_token(self):
        token = "header.payload.signature"
        client = PicSureClient(base_url=BASE_URL, token=token)
        session = Session(
            client=client,
            user_email="researcher@university.edu",
            token_expiration="2026-06-15T00:00:00Z",
        )

        assert token not in session.user_email
        assert token not in session.token_expiration
        assert "signature" not in session.token_expiration

    def test_no_public_attribute_returns_the_token(self):
        token = "header.payload.signature"
        client = PicSureClient(base_url=BASE_URL, token=token)
        session = Session(
            client=client,
            user_email="researcher@university.edu",
            token_expiration="2026-06-15T00:00:00Z",
        )

        public = [
            getattr(session, name) for name in dir(session) if not name.startswith("_")
        ]
        assert not any(value == token for value in public if isinstance(value, str))


BASE_URL = "https://test.example.com"
TOKEN = "test-token"


def _make_live_session() -> Session:
    from picsure._transport.client import PicSureClient

    client = PicSureClient(base_url=BASE_URL, token=TOKEN)
    return Session(
        client=client,
        user_email="test@test.com",
        token_expiration="2026-12-31T00:00:00Z",
    )


def _client() -> PicSureClient:
    return PicSureClient(base_url=BASE_URL, token=TOKEN)


def _session_on_backend(
    client: PicSureClient,
    *,
    backend: str = "auth",
) -> Session:
    return Session(
        client=client,
        user_email="x@y.com",
        token_expiration="2030-01-01",
        backend=backend,
    )


def _metadata_envelope(
    *,
    select: list[str],
    phenotypic: dict | None,
    result_type: str | None = "COUNT",
) -> dict:  # type: ignore[type-arg]
    envelope = {
        "status": "COMPLETED",
        "resourceID": "resource-uuid-aaaa",
        "picsureResultId": "abc-123",
        "resourceResultId": "result-1",
        "startTime": 1715000000000,
        "resultMetadata": {
            "queryJson": {
                "@type": "GeneralQueryRequest",
                "resourceUUID": "resource-uuid-aaaa",
                "resourceCredentials": {},
                "query": {
                    "select": select,
                    "phenotypicClause": phenotypic,
                    "genomicFilters": [],
                    "expectedResultType": "COUNT",
                    "picsureId": None,
                    "id": None,
                },
            },
            "queryResultMetadata": "",
        },
    }
    if result_type is None:
        del envelope["resultMetadata"]["queryJson"]["query"]["expectedResultType"]
    else:
        envelope["resultMetadata"]["queryJson"]["query"]["expectedResultType"] = (
            result_type
        )
    return envelope


_CONCEPTS_URL = (
    f"{BASE_URL}{_CONCEPTS_PATH}?page_number=0&page_size={_DEFAULT_PAGE_SIZE}"
)
_FACETS_URL = f"{BASE_URL}{_FACETS_PATH}"
# The auth HPDS query-lifecycle base (submit/status/result/sync).
_AUTH_QUERY_BASE = f"{BASE_URL}{query_prefix('auth')}/query"

_SAVED_QUERY_ID = "11111111-2222-3333-4444-555555555555"
_JOB_ID = "6b2f4d1e-9c3a-4f5b-8d7e-1a2b3c4d5e6f"


def _mock_auth_job(content: bytes) -> respx.Route:
    """Mock the submit, status and result routes of one finished query.

    Returns the submit route, whose request body carries the result type.
    """
    submit = respx.post(_AUTH_QUERY_BASE).mock(
        return_value=httpx.Response(200, json={"picsureResultId": _JOB_ID})
    )
    respx.get(f"{_AUTH_QUERY_BASE}/{_JOB_ID}/status").mock(
        return_value=httpx.Response(200, json={"status": "AVAILABLE"})
    )
    respx.get(f"{_AUTH_QUERY_BASE}/{_JOB_ID}/result").mock(
        return_value=httpx.Response(200, content=content)
    )
    return submit


def _meta_url(query_id: str, backend: str = "auth") -> str:
    return f"{BASE_URL}" + query_metadata_path(backend, query_id)


class TestSessionSearch:
    @respx.mock
    def test_search_returns_dataframe(self, search_response):
        respx.post(_CONCEPTS_URL).mock(
            return_value=httpx.Response(200, json=search_response)
        )

        session = _make_live_session()
        df = session.searchDictionary("sex")

        assert isinstance(df, pd.DataFrame)
        assert len(df) == 3

    @respx.mock
    def test_search_empty_term(self, search_response):
        respx.post(_CONCEPTS_URL).mock(
            return_value=httpx.Response(200, json=search_response)
        )

        session = _make_live_session()
        df = session.searchDictionary()

        assert isinstance(df, pd.DataFrame)

    @respx.mock
    def test_search_forwards_consents(self, search_response):
        route = respx.post(_CONCEPTS_URL).mock(
            return_value=httpx.Response(200, json=search_response)
        )
        from picsure._transport.client import PicSureClient

        client = PicSureClient(base_url=BASE_URL, token=TOKEN)
        session = Session(
            client=client,
            user_email="u@e.com",
            token_expiration="",
            consents=["phs000007.c1"],
        )
        session.searchDictionary("age")
        body = __import__("json").loads(route.calls[0].request.content)
        assert body["consents"] == ["phs000007.c1"]

    @respx.mock
    def test_search_forwards_page_and_page_size(self, search_response):
        route = respx.post(
            f"{BASE_URL}{_CONCEPTS_PATH}?page_number=2&page_size=50"
        ).mock(return_value=httpx.Response(200, json=search_response))

        session = _make_live_session()
        df = session.searchDictionary("sex", page=2, page_size=50)

        assert len(route.calls) == 1
        assert route.calls[0].request.url.params["page_number"] == "2"
        assert route.calls[0].request.url.params["page_size"] == "50"
        assert df.attrs["page"] == 2
        assert df.attrs["page_size"] == 50

    @respx.mock
    def test_search_without_page_collects_every_page(self):
        first = respx.post(_CONCEPTS_URL).mock(
            return_value=httpx.Response(
                200,
                json={
                    "content": [{"conceptPath": "\\a\\", "name": "a"}],
                    "totalElements": 2,
                    "last": False,
                },
            )
        )
        second = respx.post(
            f"{BASE_URL}{_CONCEPTS_PATH}?page_number=1&page_size={_DEFAULT_PAGE_SIZE}"
        ).mock(
            return_value=httpx.Response(
                200,
                json={
                    "content": [{"conceptPath": "\\b\\", "name": "b"}],
                    "totalElements": 2,
                    "last": True,
                },
            )
        )

        session = _make_live_session()
        df = session.searchDictionary()

        assert first.called
        assert second.called
        assert len(df) == 2
        assert df.attrs["page"] is None
        assert df.attrs["pages_fetched"] == 2
        assert df.attrs["has_more"] is False

    def test_search_rejects_bad_page_before_any_request(self):
        session = _make_live_session()
        with pytest.raises(PicSureValidationError, match="zero-based"):
            session.searchDictionary("sex", page=-1)


class TestSessionFacets:
    @respx.mock
    def test_facets_returns_facet_set(self, facets_response):
        respx.post(_FACETS_URL).mock(
            return_value=httpx.Response(200, json=facets_response)
        )

        session = _make_live_session()
        fs = session.facets()

        from picsure._models.facet import FacetSet

        assert isinstance(fs, FacetSet)
        view = fs.view()
        assert "dataset_id" in view
        assert "data_type" in view

    @respx.mock
    def test_facets_can_add_and_use_in_search(self, facets_response, search_response):
        respx.post(_FACETS_URL).mock(
            return_value=httpx.Response(200, json=facets_response)
        )
        concepts_route = respx.post(_CONCEPTS_URL).mock(
            return_value=httpx.Response(200, json=search_response)
        )

        session = _make_live_session()
        fs = session.facets()
        fs.add("dataset_id", "phs000007")
        session.searchDictionary("sex", facets=fs)

        import json

        last_body = json.loads(concepts_route.calls[-1].request.content)
        assert len(last_body["facets"]) == 1
        sent = last_body["facets"][0]
        assert sent["category"] == "dataset_id"
        assert sent["name"] == "phs000007"
        assert sent["categoryRef"]["name"] == "dataset_id"

    @respx.mock
    def test_facets_forwards_term(self, facets_response):
        route = respx.post(_FACETS_URL).mock(
            return_value=httpx.Response(200, json=facets_response)
        )

        session = _make_live_session()
        session.facets(term="blood")

        import json

        body = json.loads(route.calls[0].request.content)
        assert body["search"] == "blood"

    @respx.mock
    def test_facets_forwards_term_and_facets(self, facets_response):
        # Two calls: first loads the FacetCategory list, second re-queries
        # with the current term + selection.
        route = respx.post(_FACETS_URL).mock(
            return_value=httpx.Response(200, json=facets_response)
        )

        session = _make_live_session()
        fs = session.facets()
        fs.add("dataset_id", "phs000007")
        session.facets(term="blood", facets=fs)

        import json

        body = json.loads(route.calls[-1].request.content)
        assert body["search"] == "blood"
        assert len(body["facets"]) == 1
        assert body["facets"][0]["name"] == "phs000007"


class TestSessionShowAllFacets:
    @respx.mock
    def test_show_all_facets_returns_dataframe(self, facets_response):
        respx.post(_FACETS_URL).mock(
            return_value=httpx.Response(200, json=facets_response)
        )

        session = _make_live_session()
        df = session.showAllFacets()

        assert isinstance(df, pd.DataFrame)
        assert list(df.columns) == [
            "category",
            "Category Display",
            "display",
            "description",
            "value",
            "count",
        ]
        assert len(df) == 7

    @respx.mock
    def test_show_all_facets_forwards_term_and_facets(self, facets_response):
        route = respx.post(_FACETS_URL).mock(
            return_value=httpx.Response(200, json=facets_response)
        )

        session = _make_live_session()
        fs = session.facets()
        fs.add("dataset_id", "phs000007")
        session.showAllFacets(term="blood", facets=fs)

        import json

        body = json.loads(route.calls[-1].request.content)
        assert body["search"] == "blood"
        assert len(body["facets"]) == 1
        assert body["facets"][0]["name"] == "phs000007"


class TestSessionRunQuery:
    @respx.mock
    def test_run_query_count(self):
        respx.post(f"{_AUTH_QUERY_BASE}/sync").mock(
            return_value=httpx.Response(200, content=b"42")
        )
        from picsure._models.clause import Clause, PhenotypicFilterType
        from picsure._models.count_result import CountResult

        session = _make_live_session()
        clause = Clause(
            keys=["\\sex\\"], type=PhenotypicFilterType.FILTER, categories=["Male"]
        )
        result = session.runQuery(clause, type="count")

        assert isinstance(result, CountResult)
        assert result.value == 42
        assert result.obfuscated is False

    @respx.mock
    def test_run_query_participant(self, participant_response):
        _mock_auth_job(participant_response)
        from picsure._models.clause import Clause, PhenotypicFilterType

        session = _make_live_session()
        clause = Clause(
            keys=["\\sex\\"], type=PhenotypicFilterType.FILTER, categories=["Male"]
        )
        df = session.runQuery(clause, type="participant")

        assert isinstance(df, pd.DataFrame)
        assert len(df) == 5


class TestSessionExport:
    @respx.mock
    def test_export_pfb(self, tmp_path):
        # Session.exportAsPFB drives the async flow:
        # submit -> poll status -> stream result.
        _mock_auth_job(b"pfb_data")
        from unittest.mock import patch

        from picsure._models.clause import Clause, PhenotypicFilterType

        session = _make_live_session()
        clause = Clause(
            keys=["\\sex\\"], type=PhenotypicFilterType.FILTER, categories=["Male"]
        )
        output = tmp_path / "test.pfb"
        with patch("picsure._services.query_run.time.sleep"):
            session.exportAsPFB(clause, output)

        assert output.exists()
        assert output.read_bytes() == b"pfb_data"

    def test_export_pfb_rejects_open_session(self, tmp_path):
        # Open-access deployments don't expose the authorized async
        # flow that PFB export depends on. Surface that as a clear
        # validation error instead of letting the request 401 deep in
        # the async polling loop.
        from picsure._models.clause import Clause, PhenotypicFilterType
        from picsure.errors import PicSureValidationError

        client = MagicMock()
        session = Session(
            client=client,
            user_email="anonymous",
            token_expiration="N/A",
            backend="open",
        )
        clause = Clause(
            keys=["\\sex\\"], type=PhenotypicFilterType.FILTER, categories=["Male"]
        )
        output = tmp_path / "test.pfb"

        with pytest.raises(PicSureValidationError, match="open-access"):
            session.exportAsPFB(clause, output)

        # The submit endpoint must not have been hit — the guard fires
        # before any HTTP traffic.
        assert client.post_json.call_count == 0
        assert client.get_json.call_count == 0
        assert client.get_raw_to_file.call_count == 0
        assert not output.exists()

    def test_save_query_by_name_forwards_to_service(self, monkeypatch):
        # Verify Session.saveQueryByName forwards to the service layer with
        # the session-bound client and backend.
        from picsure._models import session as session_module

        session = _make_session()
        clause = Clause(
            keys=["\\sex\\"], type=PhenotypicFilterType.FILTER, categories=["Male"]
        )

        captured: dict[str, object] = {}

        def fake_save(
            client,
            query,
            name,
            *,
            backend,
            overwrite,
            query_type,
        ):
            captured["query_type"] = query_type
            captured["client"] = client
            captured["query"] = query
            captured["name"] = name
            captured["backend"] = backend
            captured["overwrite"] = overwrite
            return "qid-fake-001"

        # The session lazy-imports save_query_by_name, so patch the module
        # the service lives in.
        from picsure._services import query_save

        monkeypatch.setattr(query_save, "save_query_by_name", fake_save)

        qid = session.saveQueryByName(clause, "Cohort A", overwrite=True)

        assert qid == "qid-fake-001"
        assert captured["client"] is session._client
        assert captured["query"] is clause
        assert captured["name"] == "Cohort A"
        assert captured["backend"] == "auth"
        assert captured["overwrite"] is True
        assert captured["query_type"] == "count"

        session.saveQueryByName(clause, "Cohort A", type="pfb")
        assert captured["query_type"] == "pfb"
        assert captured["overwrite"] is False
        # Silence unused-import warning from ruff for the imported alias.
        assert session_module.Session is Session

    def test_export_csv(self, tmp_path):
        session = _make_session()
        df = pd.DataFrame({"id": [1, 2], "name": ["A", "B"]})
        output = tmp_path / "test.csv"
        session.exportCSV(df, output)

        assert output.exists()
        assert "id,name" in output.read_text()

    def test_export_tsv(self, tmp_path):
        session = _make_session()
        df = pd.DataFrame({"id": [1, 2], "name": ["A", "B"]})
        output = tmp_path / "test.tsv"
        session.exportTSV(df, output)

        assert output.exists()
        assert "id\tname" in output.read_text()


class TestSessionClose:
    def test_close_calls_client_close(self):
        session = _make_session()
        session.close()
        session._client.close.assert_called_once()

    def test_close_is_idempotent(self):
        session = _make_session()
        session.close()
        # A second close() must not raise.
        session.close()

    def test_context_manager_returns_session(self):
        session = _make_session()
        with session as s:
            assert s is session

    def test_context_manager_closes_on_exit(self):
        session = _make_session()
        with session:
            pass
        session._client.close.assert_called_once()

    def test_context_manager_closes_on_exception(self):
        session = _make_session()
        with pytest.raises(RuntimeError), session:  # noqa: PT012
            raise RuntimeError("boom")
        session._client.close.assert_called_once()


class TestSessionLoadQueryByID:
    @respx.mock
    def test_hits_unversioned_metadata_endpoint(self):
        # loadQueryByID reads the /picsure/hpds/{backend}/query/{id}/metadata
        # route, never the retired versioned one.
        client = _client()
        session = _session_on_backend(client)
        body = _metadata_envelope(
            select=[],
            phenotypic={
                "phenotypicFilterType": "FILTER",
                "conceptPath": "\\phs1\\sex\\",
                "values": ["Male"],
                "not": False,
            },
        )
        current = respx.get(_meta_url(_SAVED_QUERY_ID)).mock(
            return_value=httpx.Response(200, json=body)
        )
        versioned = respx.get(
            f"{BASE_URL}/picsure/hpds/auth/v3/query/{_SAVED_QUERY_ID}/metadata"
        ).mock(return_value=httpx.Response(200, json=body))
        result = session.loadQueryByID(_SAVED_QUERY_ID)
        assert current.called
        assert not versioned.called
        assert isinstance(result, Clause)
        assert result.type == PhenotypicFilterType.FILTER


class TestSessionRunQueryByID:
    @respx.mock
    def test_run_query_by_id_count(self):
        # runQueryByID should load the saved query from /metadata, then
        # execute it against /query/sync and return a CountResult.
        from picsure._models.count_result import CountResult

        client = _client()
        session = _session_on_backend(client)
        body = _metadata_envelope(
            select=[],
            phenotypic={
                "phenotypicFilterType": "FILTER",
                "conceptPath": "\\phs1\\sex\\",
                "values": ["Male"],
                "not": False,
            },
        )
        metadata = respx.get(_meta_url(_SAVED_QUERY_ID)).mock(
            return_value=httpx.Response(200, json=body)
        )
        sync = respx.post(f"{_AUTH_QUERY_BASE}/sync").mock(
            return_value=httpx.Response(200, content=b"42")
        )

        result = session.runQueryByID(_SAVED_QUERY_ID, type="count")

        assert metadata.called
        assert sync.called
        assert isinstance(result, CountResult)
        assert result.value == 42

    @respx.mock
    def test_run_query_by_id_participant(self, participant_response):
        client = _client()
        session = _session_on_backend(client)
        body = _metadata_envelope(
            select=["\\phs1\\age\\"],
            phenotypic={
                "phenotypicFilterType": "FILTER",
                "conceptPath": "\\phs1\\sex\\",
                "values": ["Male"],
                "not": False,
            },
        )
        respx.get(_meta_url(_SAVED_QUERY_ID)).mock(
            return_value=httpx.Response(200, json=body)
        )
        _mock_auth_job(participant_response)

        df = session.runQueryByID(_SAVED_QUERY_ID, type="participant")

        assert isinstance(df, pd.DataFrame)
        assert len(df) == 5

    @respx.mock
    @pytest.mark.parametrize("saved_type", ["DATAFRAME", "DATAFRAME_TIMESERIES"])
    def test_run_query_by_id_without_a_type_reruns_the_saved_type(
        self, participant_response, saved_type
    ):
        session = _session_on_backend(_client())
        respx.get(_meta_url(_SAVED_QUERY_ID)).mock(
            return_value=httpx.Response(
                200,
                json=_metadata_envelope(
                    select=["\\phs1\\age\\"],
                    phenotypic=None,
                    result_type=saved_type,
                ),
            )
        )
        submit = _mock_auth_job(participant_response)

        df = session.runQueryByID(_SAVED_QUERY_ID)

        assert isinstance(df, pd.DataFrame)
        body = json.loads(submit.calls.last.request.content)
        assert body["query"]["expectedResultType"] == saved_type

    @respx.mock
    @pytest.mark.parametrize("saved_type", ["COUNT", None])
    def test_run_query_by_id_without_a_type_counts_a_saved_count(self, saved_type):
        from picsure._models.count_result import CountResult

        session = _session_on_backend(_client())
        respx.get(_meta_url(_SAVED_QUERY_ID)).mock(
            return_value=httpx.Response(
                200,
                json=_metadata_envelope(
                    select=[],
                    phenotypic={
                        "phenotypicFilterType": "FILTER",
                        "conceptPath": "\\phs1\\sex\\",
                        "values": ["Male"],
                        "not": False,
                    },
                    result_type=saved_type,
                ),
            )
        )
        respx.post(f"{_AUTH_QUERY_BASE}/sync").mock(
            return_value=httpx.Response(200, content=b"42")
        )

        result = session.runQueryByID(_SAVED_QUERY_ID)

        assert isinstance(result, CountResult)
        assert result.value == 42

    @respx.mock
    def test_run_query_by_id_type_overrides_the_saved_type(self):
        from picsure._models.count_result import CountResult

        session = _session_on_backend(_client())
        respx.get(_meta_url(_SAVED_QUERY_ID)).mock(
            return_value=httpx.Response(
                200,
                json=_metadata_envelope(
                    select=["\\phs1\\age\\"],
                    phenotypic=None,
                    result_type="DATAFRAME",
                ),
            )
        )
        respx.post(f"{_AUTH_QUERY_BASE}/sync").mock(
            return_value=httpx.Response(200, content=b"42")
        )

        result = session.runQueryByID(_SAVED_QUERY_ID, type="count")

        assert isinstance(result, CountResult)

    @respx.mock
    @pytest.mark.parametrize(
        ("saved_type", "message"),
        [
            ("DATAFRAME_PFB", "exportAsPFB"),
            ("INFO_COLUMN_LISTING", "'INFO_COLUMN_LISTING'"),
        ],
    )
    def test_run_query_by_id_without_a_type_rejects_a_saved_type_it_cannot_run(
        self, saved_type, message
    ):
        session = _session_on_backend(_client())
        respx.get(_meta_url(_SAVED_QUERY_ID)).mock(
            return_value=httpx.Response(
                200,
                json=_metadata_envelope(
                    select=["\\phs1\\age\\"],
                    phenotypic=None,
                    result_type=saved_type,
                ),
            )
        )

        with pytest.raises(PicSureValidationError, match=message):
            session.runQueryByID(_SAVED_QUERY_ID)

    @respx.mock
    @pytest.mark.parametrize(
        ("run_type", "saved_type", "sent_type"),
        [
            (None, "DATAFRAME", "DATAFRAME"),
            (None, "DATAFRAME_TIMESERIES", "DATAFRAME_TIMESERIES"),
            ("participant", "DATAFRAME", "DATAFRAME"),
            ("timestamp", "DATAFRAME", "DATAFRAME_TIMESERIES"),
        ],
    )
    def test_run_query_by_id_on_a_stored_sample_query_submits_sample(
        self, participant_response, run_type, saved_type, sent_type
    ):
        session = _session_on_backend(_client())
        envelope = _metadata_envelope(
            select=["\\phs1\\age\\"], phenotypic=None, result_type=saved_type
        )
        envelope["resultMetadata"]["queryJson"]["query"]["sample"] = True
        respx.get(_meta_url(_SAVED_QUERY_ID)).mock(
            return_value=httpx.Response(200, json=envelope)
        )
        submit = _mock_auth_job(participant_response)

        if run_type is None:
            df = session.runQueryByID(_SAVED_QUERY_ID)
        else:
            df = session.runQueryByID(_SAVED_QUERY_ID, type=run_type)

        assert isinstance(df, pd.DataFrame)
        assert submit.call_count == 1
        assert json.loads(submit.calls.last.request.content) == {
            "query": {
                "select": [*GLOBAL_VARIABLES, "\\phs1\\age\\"],
                "phenotypicClause": None,
                "genomicFilters": [],
                "expectedResultType": sent_type,
                "picsureId": None,
                "id": None,
                "sample": True,
            }
        }

    @respx.mock
    @pytest.mark.parametrize("stored", [None, False, "true", 1])
    def test_run_query_by_id_submits_no_sample_unless_the_stored_value_is_true(
        self, participant_response, stored
    ):
        session = _session_on_backend(_client())
        envelope = _metadata_envelope(
            select=["\\phs1\\age\\"], phenotypic=None, result_type="DATAFRAME"
        )
        envelope["resultMetadata"]["queryJson"]["query"]["sample"] = stored
        respx.get(_meta_url(_SAVED_QUERY_ID)).mock(
            return_value=httpx.Response(200, json=envelope)
        )
        submit = _mock_auth_job(participant_response)

        session.runQueryByID(_SAVED_QUERY_ID)

        assert json.loads(submit.calls.last.request.content) == {
            "query": {
                "select": [*GLOBAL_VARIABLES, "\\phs1\\age\\"],
                "phenotypicClause": None,
                "genomicFilters": [],
                "expectedResultType": "DATAFRAME",
                "picsureId": None,
                "id": None,
            }
        }

    def test_run_query_by_id_rejects_blank_id(self):
        from picsure.errors import PicSureValidationError

        session = _make_live_session()
        with pytest.raises(PicSureValidationError, match="non-empty query ID"):
            session.runQueryByID("   ", type="count")


class TestSessionBackendIsValidated:
    """The backend string is interpolated into every HPDS path."""

    def test_unknown_backend_raises(self):
        from picsure._transport.client import PicSureClient
        from picsure.errors import PicSureValidationError

        with pytest.raises(PicSureValidationError, match="backend must be one of"):
            Session(
                client=PicSureClient(base_url=BASE_URL),
                user_email="u@example.com",
                token_expiration="N/A",
                backend="aut",
            )

    def test_both_real_backends_are_accepted(self):
        from picsure._transport.client import PicSureClient

        for backend in ("auth", "open"):
            session = Session(
                client=PicSureClient(base_url=BASE_URL),
                user_email="u@example.com",
                token_expiration="N/A",
                backend=backend,
            )
            assert session._backend == backend

    def test_the_session_and_the_path_builders_give_the_same_message(self):
        with pytest.raises(PicSureValidationError) as from_session:
            Session(
                client=PicSureClient(base_url=BASE_URL),
                user_email="u@example.com",
                token_expiration="N/A",
                backend="aut",
            )

        with pytest.raises(PicSureValidationError) as from_paths:
            query_prefix("aut")

        assert str(from_session.value) == str(from_paths.value)


class TestSessionSavedQueryIdValidation:
    def test_load_query_by_id_rejects_a_non_uuid_id(self):
        session = _make_live_session()
        with pytest.raises(PicSureValidationError, match="not a valid query ID"):
            session.loadQueryByID("abc-123")

    def test_run_query_by_id_rejects_a_non_uuid_id(self):
        session = _make_live_session()
        with pytest.raises(PicSureValidationError, match="not a valid query ID"):
            session.runQueryByID("abc-123", type="count")
