from pathlib import Path
from unittest.mock import patch

import httpx
import pandas as pd
import pytest
import respx

from picsure._models.clause import Clause, PhenotypicFilterType
from picsure._models.count_result import CountResult
from picsure._models.query import Query
from picsure._services._hpds_paths import query_prefix
from picsure._services.export import export_csv, export_pfb, export_tsv
from picsure._services.query_run import GLOBAL_VARIABLES
from picsure._transport.client import PicSureClient
from picsure.errors import (
    PicSureConnectionError,
    PicSureConsentDeniedError,
    PicSureError,
    PicSureQueryError,
    PicSureValidationError,
)

BASE_URL = "https://test.example.com"
TOKEN = "test-token"
QUERY_ID = "3fa85f64-5717-4562-b3fc-2c963f66afa6"

SUBMIT_URL = f"{BASE_URL}{query_prefix('auth')}/query"
STATUS_URL = f"{BASE_URL}{query_prefix('auth')}/query/{QUERY_ID}/status"
RESULT_URL = f"{BASE_URL}{query_prefix('auth')}/query/{QUERY_ID}/result"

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


class TestExportPFBHappyPath:
    @respx.mock
    def test_writes_bytes_to_file_after_polling(self, tmp_path):
        respx.post(SUBMIT_URL).mock(return_value=_submit_ok())
        respx.get(STATUS_URL).mock(
            side_effect=[_status("PENDING"), _status("AVAILABLE")]
        )
        respx.get(RESULT_URL).mock(
            return_value=httpx.Response(200, content=b"pfb_content")
        )

        output = tmp_path / "out.pfb"
        with patch(SLEEP) as sleep_mock:
            export_pfb(_make_client(), _simple_clause(), output, backend="auth")

        assert output.exists()
        assert output.read_bytes() == b"pfb_content"
        # .part should have been promoted away
        assert not (tmp_path / "out.pfb.part").exists()
        # One poll between PENDING and AVAILABLE means one sleep at 1s.
        sleep_mock.assert_called_once_with(1.0)

    @respx.mock
    def test_unknown_in_progress_status_keeps_polling(self, tmp_path):
        # "STARTED" is a legitimate in-flight HPDS status that is not in the
        # old hardcoded set; it must not abort the export.
        respx.post(SUBMIT_URL).mock(return_value=_submit_ok())
        respx.get(STATUS_URL).mock(
            side_effect=[_status("STARTED"), _status("AVAILABLE")]
        )
        respx.get(RESULT_URL).mock(
            return_value=httpx.Response(200, content=b"pfb_content")
        )

        output = tmp_path / "out.pfb"
        with patch(SLEEP) as sleep_mock:
            export_pfb(_make_client(), _simple_clause(), output, backend="auth")

        assert output.exists()
        assert output.read_bytes() == b"pfb_content"
        sleep_mock.assert_called_once_with(1.0)

    @respx.mock
    def test_sends_pfb_result_type(self, tmp_path):
        import json

        submit_route = respx.post(SUBMIT_URL).mock(return_value=_submit_ok())
        respx.get(STATUS_URL).mock(return_value=_status("AVAILABLE"))
        respx.get(RESULT_URL).mock(return_value=httpx.Response(200, content=b"pfb"))

        with patch(SLEEP):
            export_pfb(
                _make_client(),
                _simple_clause(),
                tmp_path / "out.pfb",
                backend="auth",
            )

        body = json.loads(submit_route.calls[0].request.content)
        assert body["query"]["expectedResultType"] == "DATAFRAME_PFB"
        # The filter variable is returned as a PFB column without being
        # repeated in includeConcepts.
        assert body["query"]["select"] == [*GLOBAL_VARIABLES, "\\phs1\\sex\\"]

    @respx.mock
    def test_export_pfb_sends_sample(self, tmp_path):
        import json

        submit_route = respx.post(SUBMIT_URL).mock(return_value=_submit_ok())
        respx.get(STATUS_URL).mock(return_value=_status("AVAILABLE"))
        respx.get(RESULT_URL).mock(return_value=httpx.Response(200, content=b"pfb"))

        with patch(SLEEP):
            export_pfb(
                _make_client(),
                Query(phenotypicFilter=_simple_clause(), sample=True),
                tmp_path / "out.pfb",
                backend="auth",
            )

        body = json.loads(submit_route.calls[0].request.content)
        assert body["query"]["sample"] is True

    @respx.mock
    def test_export_pfb_omits_sample_by_default(self, tmp_path):
        import json

        submit_route = respx.post(SUBMIT_URL).mock(return_value=_submit_ok())
        respx.get(STATUS_URL).mock(return_value=_status("AVAILABLE"))
        respx.get(RESULT_URL).mock(return_value=httpx.Response(200, content=b"pfb"))

        with patch(SLEEP):
            export_pfb(
                _make_client(),
                Query(phenotypicFilter=_simple_clause()),
                tmp_path / "out.pfb",
                backend="auth",
            )

        body = json.loads(submit_route.calls[0].request.content)
        assert "sample" not in body["query"]


class TestExportPFBBackoff:
    @respx.mock
    def test_exponential_backoff_sequence(self, tmp_path):
        respx.post(SUBMIT_URL).mock(return_value=_submit_ok())
        # 6 PENDING responses, then AVAILABLE.
        respx.get(STATUS_URL).mock(
            side_effect=[
                _status("PENDING"),
                _status("PENDING"),
                _status("PENDING"),
                _status("PENDING"),
                _status("PENDING"),
                _status("PENDING"),
                _status("AVAILABLE"),
            ]
        )
        respx.get(RESULT_URL).mock(return_value=httpx.Response(200, content=b"x"))

        with patch(SLEEP) as sleep_mock:
            export_pfb(
                _make_client(),
                _simple_clause(),
                tmp_path / "out.pfb",
                backend="auth",
            )

        intervals = [call.args[0] for call in sleep_mock.call_args_list]
        assert intervals == [1.0, 2.0, 4.0, 8.0, 10.0, 10.0]

    @respx.mock
    def test_backoff_caps_at_ten_seconds(self, tmp_path):
        respx.post(SUBMIT_URL).mock(return_value=_submit_ok())
        respx.get(STATUS_URL).mock(
            side_effect=[_status("PENDING")] * 10 + [_status("AVAILABLE")]
        )
        respx.get(RESULT_URL).mock(return_value=httpx.Response(200, content=b"x"))

        with patch(SLEEP) as sleep_mock:
            export_pfb(
                _make_client(),
                _simple_clause(),
                tmp_path / "out.pfb",
                backend="auth",
            )

        intervals = [call.args[0] for call in sleep_mock.call_args_list]
        assert intervals[:4] == [1.0, 2.0, 4.0, 8.0]
        assert len(intervals) == 10
        assert all(v == 10.0 for v in intervals[4:])


class TestExportPFBErrorStatus:
    @respx.mock
    def test_error_status_raises_query_error(self, tmp_path):
        respx.post(SUBMIT_URL).mock(return_value=_submit_ok())
        respx.get(STATUS_URL).mock(side_effect=[_status("STARTED"), _status("ERROR")])

        output = tmp_path / "out.pfb"
        with (
            patch(SLEEP),
            pytest.raises(PicSureQueryError, match="status=ERROR"),
        ):
            export_pfb(_make_client(), _simple_clause(), output, backend="auth")

        assert not output.exists()
        assert not (tmp_path / "out.pfb.part").exists()


class TestExportPFBTimeout:
    @respx.mock
    def test_the_budget_is_the_client_timeout(self, tmp_path, clock):
        respx.post(SUBMIT_URL).mock(return_value=_submit_ok())
        respx.get(STATUS_URL).mock(return_value=_status("PENDING"))
        client = PicSureClient(base_url=BASE_URL, token=TOKEN, timeout=20.0)

        with pytest.raises(PicSureConnectionError) as info:
            export_pfb(client, _simple_clause(), tmp_path / "out.pfb", backend="auth")

        message = str(info.value)
        assert "the PFB export" in message
        assert "20 seconds" in message
        assert QUERY_ID in message
        assert clock.now >= 20.0
        assert not (tmp_path / "out.pfb").exists()
        assert not (tmp_path / "out.pfb.part").exists()


class TestExportPFB4xx:
    @respx.mock
    def test_result_consent_denied_raises_typed_error_without_output(self, tmp_path):
        respx.post(SUBMIT_URL).mock(return_value=_submit_ok())
        respx.get(STATUS_URL).mock(return_value=_status("AVAILABLE"))
        respx.get(RESULT_URL).mock(
            return_value=httpx.Response(
                403,
                json={
                    "errorType": "consent_denied",
                    "message": "You no longer have consent for this saved result",
                },
            )
        )

        output = tmp_path / "out.pfb"
        with pytest.raises(PicSureConsentDeniedError) as exc_info:
            export_pfb(_make_client(), _simple_clause(), output, backend="auth")

        exc = exc_info.value
        assert exc.status_code == 403
        assert exc.error_type == "consent_denied"
        assert exc.server_message == "You no longer have consent for this saved result"
        assert not output.exists()
        assert not (tmp_path / "out.pfb.part").exists()

    @respx.mock
    def test_submit_400_raises_validation_error(self, tmp_path):
        respx.post(SUBMIT_URL).mock(
            return_value=httpx.Response(400, json={"error": "bad query"})
        )

        output = tmp_path / "out.pfb"
        with pytest.raises(PicSureValidationError):
            export_pfb(_make_client(), _simple_clause(), output, backend="auth")

        assert not output.exists()
        assert not (tmp_path / "out.pfb.part").exists()

    @respx.mock
    def test_status_404_raises_query_error(self, tmp_path):
        respx.post(SUBMIT_URL).mock(return_value=_submit_ok())
        respx.get(STATUS_URL).mock(return_value=httpx.Response(404, text=""))

        output = tmp_path / "out.pfb"
        with (
            patch(SLEEP),
            pytest.raises(PicSureQueryError),
        ):
            export_pfb(_make_client(), _simple_clause(), output, backend="auth")

        assert not output.exists()
        assert not (tmp_path / "out.pfb.part").exists()

    @respx.mock
    def test_result_422_raises_validation_error(self, tmp_path):
        respx.post(SUBMIT_URL).mock(return_value=_submit_ok())
        respx.get(STATUS_URL).mock(return_value=_status("AVAILABLE"))
        respx.get(RESULT_URL).mock(
            return_value=httpx.Response(422, json={"error": "bad state"})
        )

        output = tmp_path / "out.pfb"
        with (
            patch(SLEEP),
            pytest.raises(PicSureValidationError),
        ):
            export_pfb(_make_client(), _simple_clause(), output, backend="auth")

        assert not output.exists()
        assert not (tmp_path / "out.pfb.part").exists()

    @respx.mock
    def test_server_error_on_submit_raises_connection_error(self, tmp_path):
        respx.post(SUBMIT_URL).mock(return_value=httpx.Response(500, text="error"))

        output = tmp_path / "out.pfb"
        with pytest.raises(PicSureConnectionError):
            export_pfb(_make_client(), _simple_clause(), output, backend="auth")

        assert not output.exists()


class TestExportPFBResultNotReady:
    @respx.mock
    def test_export_pfb_repolls_after_result_not_ready(self, tmp_path):
        respx.post(SUBMIT_URL).mock(return_value=_submit_ok())
        status = respx.get(STATUS_URL).mock(
            side_effect=[_status("AVAILABLE"), _status("PENDING"), _status("AVAILABLE")]
        )
        result = respx.get(RESULT_URL).mock(
            side_effect=[
                httpx.Response(
                    409,
                    json={
                        "errorType": "result_not_ready",
                        "message": "The result is being prepared again",
                        "requestId": "req-1",
                    },
                ),
                httpx.Response(200, content=b"pfb_content"),
            ]
        )
        output = tmp_path / "out.pfb"

        with patch(SLEEP):
            export_pfb(_make_client(), _simple_clause(), output, backend="auth")

        assert output.read_bytes() == b"pfb_content"
        assert status.call_count == 3
        assert result.call_count == 2
        assert not (tmp_path / "out.pfb.part").exists()


class TestExportPFBServerSuppliedQueryId:
    """The id the submit response carries is the server's, so it is checked.

    httpx normalizes ``..`` segments, so an unchecked id re-points the
    authenticated poll and download at another route on the same host and
    writes whatever it answers into the caller's .pfb file.
    """

    @respx.mock
    def test_a_traversal_id_is_refused_before_any_poll(self, tmp_path):
        respx.post(SUBMIT_URL).mock(
            return_value=httpx.Response(
                200, json={"picsureResultId": "../../../psama/user/me/consents"}
            )
        )

        output = tmp_path / "out.pfb"
        with pytest.raises(PicSureQueryError, match="not a UUID"):
            export_pfb(_make_client(), _simple_clause(), output, backend="auth")

        assert [call.request.url.path for call in respx.calls] == [
            query_prefix("auth") + "/query"
        ]
        assert not output.exists()

    @respx.mock
    def test_a_non_uuid_id_is_refused(self, tmp_path):
        respx.post(SUBMIT_URL).mock(
            return_value=httpx.Response(200, json={"picsureResultId": "abc-123"})
        )

        with pytest.raises(PicSureQueryError, match="not a UUID"):
            export_pfb(
                _make_client(), _simple_clause(), tmp_path / "out.pfb", backend="auth"
            )

    @respx.mock
    def test_a_uuid_id_still_reaches_the_status_and_result_routes(self, tmp_path):
        respx.post(SUBMIT_URL).mock(return_value=_submit_ok())
        status = respx.get(STATUS_URL).mock(return_value=_status("AVAILABLE"))
        result = respx.get(RESULT_URL).mock(
            return_value=httpx.Response(200, content=b"pfb_content")
        )

        output = tmp_path / "out.pfb"
        export_pfb(_make_client(), _simple_clause(), output, backend="auth")

        assert status.called
        assert result.called
        assert output.read_bytes() == b"pfb_content"


class TestExportPFBAtomicWrite:
    @respx.mock
    def test_disk_write_failure_removes_partial(self, tmp_path):
        respx.post(SUBMIT_URL).mock(return_value=_submit_ok())
        respx.get(STATUS_URL).mock(return_value=_status("AVAILABLE"))
        respx.get(RESULT_URL).mock(
            return_value=httpx.Response(200, content=b"pfb_content")
        )

        output = tmp_path / "out.pfb"
        part = tmp_path / "out.pfb.part"

        # Simulate a disk failure during the final os.replace step.
        with (
            patch(SLEEP),
            patch(
                "picsure._transport.client.os.replace",
                side_effect=OSError("disk full"),
            ),
            pytest.raises(PicSureConnectionError, match="out.pfb"),
        ):
            export_pfb(_make_client(), _simple_clause(), output, backend="auth")

        # Neither the final file nor the .part file should remain.
        assert not output.exists()
        assert not part.exists()

    @respx.mock
    def test_stream_write_failure_removes_partial(self, tmp_path):
        respx.post(SUBMIT_URL).mock(return_value=_submit_ok())
        respx.get(STATUS_URL).mock(return_value=_status("AVAILABLE"))
        respx.get(RESULT_URL).mock(
            return_value=httpx.Response(200, content=b"pfb_content")
        )

        output = tmp_path / "out.pfb"
        part = tmp_path / "out.pfb.part"

        class FullDisk:
            """A staging-file handle whose first write leaves bytes behind, then fails.

            This is what a disk filling up part-way through a download looks like.
            """

            def __init__(self, handle):  # noqa: ANN001
                self._handle = handle

            def __enter__(self):
                return self

            def __exit__(self, *_exc_info):  # noqa: ANN002
                self._handle.close()

            def write(self, _chunk):  # noqa: ANN001
                self._handle.write(b"partial")
                self._handle.flush()
                raise OSError("no space left on device")

        def failing_open(path, mode="r", *args, **kwargs):  # noqa: ANN001, ANN002, ANN003
            return FullDisk(open(path, mode, *args, **kwargs))

        with (
            patch(SLEEP),
            patch("picsure._transport.client.open", failing_open, create=True),
            pytest.raises(PicSureConnectionError, match="out.pfb"),
        ):
            export_pfb(_make_client(), _simple_clause(), output, backend="auth")

        assert not output.exists()
        assert not part.exists()


class TestExportCSV:
    def test_writes_csv_file(self, tmp_path):
        df = pd.DataFrame({"id": [1, 2], "name": ["A", "B"]})
        output = tmp_path / "test.csv"
        export_csv(df, output)

        assert output.exists()
        content = output.read_text()
        assert "id,name" in content
        assert "1,A" in content
        assert "2,B" in content

    def test_no_index_column(self, tmp_path):
        df = pd.DataFrame({"x": [1]})
        output = tmp_path / "test.csv"
        export_csv(df, output)

        content = output.read_text()
        lines = content.strip().splitlines()
        assert lines[0] == "x"
        assert lines[1] == "1"

    def test_accepts_string_path(self, tmp_path):
        df = pd.DataFrame({"x": [1]})
        output = str(tmp_path / "test.csv")
        export_csv(df, output)
        assert Path(output).exists()

    def test_empty_dataframe(self, tmp_path):
        df = pd.DataFrame(columns=["a", "b"])
        output = tmp_path / "empty.csv"
        export_csv(df, output)

        content = output.read_text().strip()
        assert content == "a,b"


class TestExportTSV:
    def test_writes_tsv_file(self, tmp_path):
        df = pd.DataFrame({"id": [1, 2], "name": ["A", "B"]})
        output = tmp_path / "test.tsv"
        export_tsv(df, output)

        assert output.exists()
        content = output.read_text()
        assert "id\tname" in content
        assert "1\tA" in content

    def test_no_index_column(self, tmp_path):
        df = pd.DataFrame({"x": [1]})
        output = tmp_path / "test.tsv"
        export_tsv(df, output)

        content = output.read_text()
        lines = content.strip().splitlines()
        assert lines[0] == "x"
        assert lines[1] == "1"

    def test_accepts_string_path(self, tmp_path):
        df = pd.DataFrame({"x": [1]})
        output = str(tmp_path / "test.tsv")
        export_tsv(df, output)
        assert Path(output).exists()


class TestDelimitedExportErrors:
    """Failures stay inside the public hierarchy and name the path."""

    @pytest.mark.parametrize("export", [export_csv, export_tsv])
    def test_unwritable_directory_raises_connection_error(self, export, tmp_path):
        output = tmp_path / "no-such-dir" / "out.csv"

        with pytest.raises(PicSureConnectionError) as info:
            export(pd.DataFrame({"x": [1]}), output)

        assert str(output) in str(info.value)
        assert isinstance(info.value.__cause__, OSError)

    @pytest.mark.parametrize("export", [export_csv, export_tsv])
    def test_unwritable_directory_is_caught_as_picsure_error(self, export, tmp_path):
        with pytest.raises(PicSureError):
            export(pd.DataFrame({"x": [1]}), tmp_path / "nope" / "out.csv")

    @pytest.mark.parametrize("export", [export_csv, export_tsv])
    def test_count_result_raises_validation_error(self, export, tmp_path):
        result = CountResult(value=42, margin=None, cap=None, raw="42")

        with pytest.raises(PicSureValidationError, match="CountResult"):
            export(result, tmp_path / "out.csv")

    @pytest.mark.parametrize("export", [export_csv, export_tsv])
    def test_non_dataframe_names_the_type_it_got(self, export, tmp_path):
        with pytest.raises(PicSureValidationError, match="got list"):
            export([1, 2, 3], tmp_path / "out.csv")

    @pytest.mark.parametrize("export", [export_csv, export_tsv])
    def test_non_dataframe_is_caught_as_picsure_error(self, export, tmp_path):
        with pytest.raises(PicSureError):
            export(None, tmp_path / "out.csv")

    @pytest.mark.parametrize(
        ("export", "expected"),
        [(export_csv, b"age\n42\n51\n"), (export_tsv, b"age\n42\n51\n")],
    )
    def test_a_series_is_written_as_one_column(self, export, expected, tmp_path):
        output = tmp_path / "out.txt"

        export(pd.Series([42, 51], name="age"), output)

        assert output.read_bytes() == expected

    @pytest.mark.parametrize("export", [export_csv, export_tsv])
    def test_a_count_result_gets_the_participant_hint(self, export, tmp_path):
        result = CountResult(value=42, margin=None, cap=None, raw="42")

        with pytest.raises(PicSureValidationError, match="type='participant'"):
            export(result, tmp_path / "out.csv")

    @pytest.mark.parametrize("export", [export_csv, export_tsv])
    def test_other_types_get_no_count_hint(self, export, tmp_path):
        with pytest.raises(PicSureValidationError) as info:
            export(["a", "b"], tmp_path / "out.csv")

        assert "got list" in str(info.value)
        assert "CountResult" not in str(info.value)
