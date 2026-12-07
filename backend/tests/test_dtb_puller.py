"""Contract checks for DTB dimensions pulling through a fake AI Gov gateway."""

import io
import json
import re
from types import SimpleNamespace

import httpx
import pytest
from openpyxl import Workbook

from semantica_dataagent.dtb_ai_gateway import (
    DtbAiGatewayFetcher,
    DtbPullAuthenticationError,
)
from semantica_dataagent.dtb_ossie import DtbPluginPuller
from semantica_dataagent.plugins import PullContext, discover

METADATA_COLUMNS = [
    "table_id",
    "table_name",
    "database_name",
    "create_time",
    "modify_time",
    "comment",
    "output_task_id",
    "output_task_name",
    "use_direction",
    "column_name",
    "seq_no",
    "column_type",
    "column_comment",
    "column_business_comment",
]
PARTITION_HEADER = (
    "table_id,table_name,database_name,create_time,modify_time,comment,"
    "partition_id,partition_name,records,partition_create_time,rk"
)


def partition_row(table_id, table_name, partition_name="", records="1", rk="1"):
    return ",".join(
        [
            str(table_id),
            table_name,
            "dimensions",
            "",
            "",
            "",
            "",
            partition_name,
            records,
            "",
            rk,
        ]
    )


def puller():
    return DtbAiGatewayFetcher()


def test_converged_dtb_puller_plugin_is_discovered():
    found = discover()
    assert ("puller", "dtb_ai_gateway") in found
    assert ("puller", "dtb") not in found
    assert ("puller", "ossie") not in found
    plugin = found[("puller", "dtb_ai_gateway")]
    assert plugin.id == "dtb_ai_gateway"
    assert plugin.display_name == "DTB (AI Gov 网关)"
    assert "interval_seconds" not in plugin.parameters_schema["properties"]


def metadata_row(
    table_id,
    table_name,
    column_name=None,
    seq_no=None,
    column_type=None,
    comment=None,
    business=None,
    database="dimensions",
):
    return [
        str(table_id),
        table_name,
        database,
        None,
        None,
        None,
        None,
        None,
        None,
        column_name,
        seq_no,
        column_type,
        comment,
        business,
    ]


def metadata_payload(rows):
    return json.dumps(
        {
            "columns": [{"name": name, "type": "VARCHAR"} for name in METADATA_COLUMNS],
            "data": rows,
        }
    ).encode()


def _table_workbook(rows):
    book = Workbook()
    book.active.append(["database_name", "table_name", "column_name", "column_type"])
    for row in rows:
        book.active.append(row)
    output = io.BytesIO()
    book.save(output)
    return output.getvalue()


class FakeGateway:
    """Serve the SQL protocol used by the puller, truncating like real DTB."""

    def __init__(
        self,
        *,
        metadata_rows,
        stats="",
        table_rows=None,
        dimension_rows=None,
        auth_keys=(),
        auth_status="503",
        auth_stage="submit",
        task=None,
    ):
        self.metadata_rows = metadata_rows
        self.stats = stats
        self.table_rows = table_rows or self._default_table_rows(metadata_rows)
        self.dimension_rows = dimension_rows or {}
        self.auth_keys = set(auth_keys)
        self.auth_status = auth_status
        self.auth_stage = auth_stage
        self.polls = {}
        self.task = (
            task
            or json.dumps(
                {
                    "columns": [{"name": "task_name"}, {"name": "task_src"}],
                    "data": [],
                }
            ).encode()
        )
        self.paths = []
        self.sqls = {}
        self.limits = {}
        self.formats = []

    @staticmethod
    def _default_table_rows(metadata_rows):
        seen = set()
        rows = []
        for row in metadata_rows:
            table_id, table_name = row[0], row[1]
            column_name, column_type = row[9], row[11]
            if table_id in seen or column_name is None:
                continue
            seen.add(table_id)
            rows.append(["dimensions", table_name, column_name, column_type])
        return rows

    @staticmethod
    def _key(sql):
        if "ORDER BY a.table_id" in sql:
            return "metadata"
        if "task_version" in sql:
            return "task"
        if "metadata_partition" in sql:
            return "stats"
        if "SELECT MAX(" in sql:
            return "max_" + re.search(
                r"hive\.dimensions\.([A-Za-z_][A-Za-z0-9_]*)", sql
            ).group(1)
        match = re.search(r"hive\.dimensions\.([A-Za-z_][A-Za-z0-9_]*)", sql)
        if match:
            return "dim_" + match.group(1)
        return "table"

    def _auth_failure(self, key, stage):
        if key in self.auth_keys and stage == self.auth_stage:
            return httpx.Response(
                200,
                json={
                    "data": {"status": self.auth_status, "message": "private upstream"}
                },
            )
        return None

    def __call__(self, request):
        assert request.headers["X-Agent-Key"] == "secret"
        assert {"cookie", "token", "x-requested-with"}.isdisjoint(request.headers)
        self.paths.append((request.method, request.url.path))
        if request.method == "POST" and request.url.path == "/async-execute":
            body = json.loads(request.content)
            assert body["dataSource"] == "doris_ai"
            assert body["env"] == 2
            key = self._key(body["sql"])
            if failure := self._auth_failure(key, "submit"):
                return failure
            self.sqls.setdefault(key, []).append(body["sql"])
            self.limits.setdefault(key, []).append(body["defaultLimit"])
            return httpx.Response(200, json={"data": {"queryKey": key}})
        key = request.url.path.rsplit("/", 1)[-1]
        assert request.method == "GET"
        if request.url.path == f"/result/{key}":
            if failure := self._auth_failure(key, "poll"):
                return failure
            self.polls[key] = self.polls.get(key, 0) + 1
            progress = 0.5 if self.polls[key] == 1 else 1.0
            return poll_response(progress=progress)
        if request.url.path == f"/download/{key}":
            if failure := self._auth_failure(key, "download"):
                return failure
            assert self.polls[key] >= 2
            format = request.url.params["format"]
            self.formats.append((key, format))
            content, content_type = self._download(key, format, self.limits[key][-1])
            return httpx.Response(
                200,
                content=content,
                headers={
                    "content-type": content_type,
                    "content-disposition": f'attachment; filename="{key}.{format}"',
                },
            )
        raise AssertionError(
            f"Unexpected gateway request: {request.method} {request.url}"
        )

    def _download(self, key, format, limit):
        if key == "metadata":
            rows = self.metadata_rows[:limit] if limit else self.metadata_rows
            return metadata_payload(rows), "application/json"
        if key == "task":
            if not limit:
                return self.task, "application/json"
            payload = json.loads(self.task)
            payload["data"] = payload["data"][:limit]
            return json.dumps(payload).encode(), "application/json"
        if key == "stats":
            lines = self.stats.splitlines(keepends=True)
            if limit:
                lines = lines[: limit + 1]
            return "".join(lines).encode(), "text/csv"
        if key.startswith("max_"):
            name = key.removeprefix("max_")
            value = self.dimension_rows.get(name, [["day_num"], [None]])[1][0]
            return json.dumps(
                {"columns": [{"name": "__partition"}], "data": [[value]]}
            ).encode(), "application/json"
        if key.startswith("dim_"):
            name = key.removeprefix("dim_")
            rows = self.dimension_rows.get(name, [["id"], ["1"]])
            header, data = rows[0], rows[1:]
            if limit:
                data = data[:limit]
            if format == "json":
                return json.dumps(
                    {
                        "columns": [{"name": col, "type": "VARCHAR"} for col in header],
                        "data": data,
                    }
                ).encode(), "application/json"
            content = (
                "\n".join(
                    ",".join("" if v is None else v for v in row)
                    for row in [header, *data]
                )
                + "\n"
            )
            return content.encode(), "text/csv"
        sql = self.sqls["table"][-1]
        rows = self.table_rows
        match = re.search(r"a\.table_name IN \(([^)]*)\)", sql)
        if match:
            allowed = set(re.findall(r"'([^']+)'", match.group(1)))
            rows = [row for row in rows if row[1] in allowed]
        if limit:
            rows = rows[:limit]
        return (
            _table_workbook(rows),
            "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
        )


def submit_response():
    return httpx.Response(200, json={"data": {"queryKey": "query-1"}})


def poll_response(**result):
    return httpx.Response(200, json={"data": {"status": "200", "data": result}})


@pytest.fixture(autouse=True)
def instant_poll(monkeypatch):
    monkeypatch.setattr(
        "semantica_dataagent.dtb_ai_gateway.time", SimpleNamespace(sleep=lambda _: None)
    )


@pytest.fixture
def run_plugin(monkeypatch):
    client = httpx.Client

    def run(fake, parameters=None):
        monkeypatch.setattr(
            "semantica_dataagent.dtb_ossie.httpx.Client",
            lambda **kwargs: client(transport=httpx.MockTransport(fake), **kwargs),
        )
        return DtbPluginPuller(fetcher=puller()).pull(
            PullContext(
                project_id="default",
                instance_id="test",
                parameters={"url": "https://gateway.test", **(parameters or {})},
                secrets={"token": "secret"},
            )
        )

    return run


def run_fetch(fake, parameters=None):
    with httpx.Client(transport=httpx.MockTransport(fake)) as client:
        return puller().fetch(client, "https://gateway.test", "secret", parameters)


def test_dimensions_metadata_uses_one_unlimited_json_query():
    fake = FakeGateway(
        metadata_rows=[
            metadata_row(1, "dim_a", "id", 1, "string", "编号", "业务编号"),
            metadata_row(1, "dim_a", "day_num", 10001, "string"),
            metadata_row(2, "dim_b", "id", 1, "string"),
        ]
    )

    with httpx.Client(transport=httpx.MockTransport(fake)) as client:
        tables = puller().fetch_dimensions_metadata(
            client, "https://gateway.test", "secret"
        )

    assert [table["tableName"] for table in tables] == ["dim_a", "dim_b"]
    assert [column["name"] for column in tables[0]["columns"]] == [
        "id",
        "day_num",
    ]
    assert tables[0]["columns"][1]["seq_no"] == 10001
    assert tables[0]["columns"][0]["business_comment"] == "业务编号"
    assert fake.limits["metadata"] == [0]
    assert fake.formats == [("metadata", "json")]
    assert "metadata_column" in fake.sqls["metadata"][0]
    assert "ORDER BY a.table_id, b.seq_no" in fake.sqls["metadata"][0]
    assert not any(path.startswith("/api/data-map") for _, path in fake.paths)


def test_dimensions_metadata_keeps_every_row_when_default_limit_is_zero():
    rows = [
        metadata_row(1, "dim_a", f"column_{index}", index, "string")
        for index in range(1, 131)
    ]
    fake = FakeGateway(metadata_rows=rows)

    with httpx.Client(transport=httpx.MockTransport(fake)) as client:
        tables = puller().fetch_dimensions_metadata(
            client, "https://gateway.test", "secret"
        )

    assert fake.limits["metadata"] == [0]
    assert len(tables[0]["columns"]) == 130


def test_dimensions_metadata_marks_invalid_column_metadata_per_table():
    fake = FakeGateway(
        metadata_rows=[
            metadata_row(1, "dim_good", "id", 1, "string"),
            metadata_row(2, "dim_bad", "id", 1, ""),
        ]
    )

    with httpx.Client(transport=httpx.MockTransport(fake)) as client:
        tables = puller().fetch_dimensions_metadata(
            client, "https://gateway.test", "secret"
        )

    assert tables[0]["error"] is None
    assert tables[1]["error"] == "invalid_column_metadata"


def test_max_tables_selects_first_tables_by_name_and_scopes_queries():
    fake = FakeGateway(
        metadata_rows=[
            metadata_row(3, "dim_c", "id", 1, "string"),
            metadata_row(1, "dim_a", "id", 1, "string"),
            metadata_row(2, "dim_b", "id", 1, "string"),
        ],
        stats=(
            PARTITION_HEADER
            + "\n"
            + partition_row(1, "dim_a")
            + "\n"
            + partition_row(2, "dim_b")
            + "\n"
            + partition_row(3, "dim_c")
            + "\n"
        ),
    )

    files, counts = run_fetch(fake, {"layer": "dimensions", "max_tables": 2})

    assert counts["failures"] == []
    assert counts["tables"] == 2
    assert sorted(name for name in files if name.startswith("dimensions/")) == [
        "dimensions/dim_a/current/rows.jsonl",
        "dimensions/dim_a/meta.json",
        "dimensions/dim_b/current/rows.jsonl",
        "dimensions/dim_b/meta.json",
    ]
    assert "output_table_name IN ('dim_a','dim_b')" in fake.sqls["task"][-1]
    assert "a.table_name IN ('dim_a','dim_b')" in fake.sqls["table"][-1]
    assert "table_name IN ('dim_a','dim_b')" in fake.sqls["stats"][-1]
    assert "LIMIT" not in fake.sqls["metadata"][-1]
    assert fake.limits["metadata"] == [0]
    assert fake.limits["task"] == [0]
    assert fake.limits["table"] == [0]
    assert fake.limits["stats"] == [0]
    assert fake.limits["dim_dim_a"] == [101]
    assert fake.limits["dim_dim_b"] == [101]
    assert not any(path.startswith("/api/data-map") for _, path in fake.paths)


def test_unpartitioned_table_reads_the_full_table_with_limit():
    fake = FakeGateway(
        metadata_rows=[metadata_row(1, "dim_a", "id", 1, "string")],
        stats=PARTITION_HEADER + "\n" + partition_row(1, "dim_a") + "\n",
        dimension_rows={"dim_a": [["id"], ["1"], ["2"]]},
    )

    files, counts = run_fetch(fake, {"layer": "dimensions", "max_tables": 1})

    assert counts["failures"] == []
    assert fake.sqls["dim_dim_a"][-1] == (
        "SELECT * FROM hive.dimensions.dim_a ORDER BY 1 LIMIT 101"
    )
    meta = json.loads(files["dimensions/dim_a/meta.json"])
    assert meta["partition_field"] is None
    assert meta["record_count"] == 2
    assert meta["truncated"] is False


def test_partitioned_table_reads_only_the_latest_partition():
    fake = FakeGateway(
        metadata_rows=[
            metadata_row(1, "dim_a", "id", 1, "string"),
            metadata_row(1, "dim_a", "day_num", 10001, "string"),
        ],
        stats=(
            PARTITION_HEADER
            + "\n"
            + partition_row(1, "dim_a", "day_num=20261105")
            + "\n"
        ),
        dimension_rows={"dim_a": [["id", "day_num"], ["1", "20261105"]]},
    )

    files, counts = run_fetch(fake, {"layer": "dimensions", "max_tables": 1})

    assert counts["failures"] == []
    assert (
        "WHERE day_num = '20261105' ORDER BY 1, 2 LIMIT 101"
        in fake.sqls["dim_dim_a"][-1]
    )
    meta = json.loads(files["dimensions/dim_a/meta.json"])
    assert meta["partition_field"] == "day_num"
    assert meta["latest_partition"] == "20261105"


def test_dimension_at_the_row_limit_is_marked_truncated():
    fake = FakeGateway(
        metadata_rows=[
            metadata_row(1, "dim_a", "id", 1, "string"),
            metadata_row(1, "dim_a", "day_num", 10001, "string"),
        ],
        stats=(
            PARTITION_HEADER
            + "\n"
            + partition_row(1, "dim_a", "day_num=20261105", "200")
            + "\n"
        ),
        dimension_rows={
            "dim_a": [["id", "day_num"]]
            + [[str(index), "20261105"] for index in range(101)]
        },
    )

    files, counts = run_fetch(fake, {"layer": "dimensions", "max_tables": 1})

    assert counts["failures"] == []
    meta = json.loads(files["dimensions/dim_a/meta.json"])
    assert meta["record_count"] == 100
    assert meta["truncated"] is True


def test_multiple_partition_fields_fail_only_that_table():
    fake = FakeGateway(
        metadata_rows=[
            metadata_row(1, "dim_bad", "day_num", 10001, "string"),
            metadata_row(1, "dim_bad", "hour_num", 10002, "string"),
            metadata_row(2, "dim_good", "day_num", 10001, "string"),
        ],
        stats=(
            PARTITION_HEADER
            + "\n"
            + partition_row(1, "dim_bad", "day_num=20261105")
            + "\n"
            + partition_row(2, "dim_good", "day_num=20261105")
            + "\n"
        ),
        dimension_rows={"dim_good": [["day_num"], ["20261105"]]},
    )

    files, counts = run_fetch(fake, {"layer": "dimensions", "max_tables": 2})

    assert counts["failures"] == [
        {"table": "dim_bad", "reason": "multiple_partition_fields"}
    ]
    assert "dimensions/dim_bad/meta.json" not in files
    assert "dimensions/dim_good/meta.json" in files


def test_partition_stats_field_mismatch_fails_only_that_table():
    fake = FakeGateway(
        metadata_rows=[
            metadata_row(1, "dim_bad", "day_num", 10001, "string"),
            metadata_row(2, "dim_good", "day_num", 10001, "string"),
        ],
        stats=(
            PARTITION_HEADER
            + "\n"
            + partition_row(1, "dim_bad", "month_num=202611")
            + "\n"
            + partition_row(2, "dim_good", "day_num=20261105")
            + "\n"
        ),
        dimension_rows={"dim_good": [["day_num"], ["20261105"]]},
    )

    files, counts = run_fetch(fake, {"layer": "dimensions", "max_tables": 2})

    assert counts["failures"] == [
        {"table": "dim_bad", "reason": "partition_stats_field_mismatch"}
    ]
    assert "dimensions/dim_bad/meta.json" not in files
    assert "dimensions/dim_good/meta.json" in files


def test_missing_partition_stats_fails_only_that_table():
    fake = FakeGateway(
        metadata_rows=[
            metadata_row(1, "dim_bad", "day_num", 10001, "string"),
            metadata_row(2, "dim_good", "day_num", 10001, "string"),
        ],
        stats=(
            PARTITION_HEADER
            + "\n"
            + partition_row(2, "dim_good", "day_num=20261105")
            + "\n"
        ),
        dimension_rows={"dim_good": [["day_num"], ["20261105"]]},
    )

    _, counts = run_fetch(fake, {"layer": "dimensions", "max_tables": 2})

    assert counts["failures"] == [
        {"table": "dim_bad", "reason": "missing_latest_partition"}
    ]


def test_all_tables_failed_raises_and_publishes_nothing():
    fake = FakeGateway(
        metadata_rows=[
            metadata_row(1, "dim_a", "day_num", 10001, "string"),
            metadata_row(1, "dim_a", "hour_num", 10002, "string"),
            metadata_row(2, "dim_b", "day_num", 10001, "string"),
            metadata_row(2, "dim_b", "hour_num", 10002, "string"),
        ],
        stats=(
            PARTITION_HEADER
            + "\n"
            + partition_row(1, "dim_a", "day_num=20261105")
            + "\n"
            + partition_row(2, "dim_b", "day_num=20261105")
            + "\n"
        ),
    )

    with pytest.raises(ValueError, match="All DTB dimension tables failed"):
        run_fetch(fake)


@pytest.mark.parametrize("status", ["401", "403", "503"])
@pytest.mark.parametrize("stage", ["submit", "poll", "download"])
def test_gateway_business_authentication_stops_the_whole_pull(
    run_plugin, status, stage
):
    fake = FakeGateway(
        metadata_rows=[
            metadata_row(1, "dim_a", "id", 1, "string"),
            metadata_row(2, "dim_b", "id", 1, "string"),
        ],
        stats=PARTITION_HEADER + "\n",
        auth_keys={"dim_dim_a"},
        auth_status=status,
        auth_stage=stage,
    )

    with pytest.raises(DtbPullAuthenticationError, match="托管 SK") as error:
        run_plugin(fake)
    assert "private upstream" not in str(error.value)
    assert "dim_dim_b" not in fake.sqls
    assert not any(
        path == "/download/dim_dim_a" for _, path in fake.paths if stage != "download"
    )


@pytest.mark.parametrize("auth_key", ["metadata", "task", "table", "stats"])
def test_authentication_failure_at_metadata_stage_stops_immediately(
    run_plugin, auth_key
):
    fake = FakeGateway(
        metadata_rows=[metadata_row(1, "dim_a", "id", 1, "string")],
        stats=PARTITION_HEADER + "\n",
        auth_keys={auth_key},
    )

    with pytest.raises(DtbPullAuthenticationError, match="托管 SK"):
        run_plugin(fake)
    assert fake.paths[-1] == ("POST", "/async-execute")
    assert auth_key not in dict(fake.formats)


@pytest.mark.parametrize("total_count", [{}, {"totalCount": 3}])
def test_query_download_rejects_nonzero_result_at_the_row_limit(total_count):
    downloads = []

    def reply(request):
        if request.url.path == "/async-execute":
            assert json.loads(request.content)["defaultLimit"] == 3
            return submit_response()
        if request.url.path == "/result/query-1":
            return poll_response(progress=1.0, **total_count)
        downloads.append(request.url.path)
        return httpx.Response(
            200,
            json={"columns": [{"name": "id"}], "data": [["1"], ["2"], ["3"]]},
            headers={"content-disposition": 'attachment; filename="query-1.json"'},
        )

    with (
        httpx.Client(transport=httpx.MockTransport(reply)) as client,
        pytest.raises(ValueError, match="DTB result truncated"),
    ):
        puller().query_download(
            client, "https://gateway.test", "secret", "select 1", "json", row_limit=3
        )
    assert downloads == ([] if total_count else ["/download/query-1"])


def test_query_download_does_not_download_failed_query():
    def reply(request):
        if request.url.path == "/async-execute":
            return submit_response()
        assert request.url.path == "/result/query-1"
        return poll_response(errorMessage="failed")

    with (
        httpx.Client(transport=httpx.MockTransport(reply)) as client,
        pytest.raises(ValueError, match="DTB 查询执行失败"),
    ):
        puller().query_download(
            client, "https://gateway.test", "secret", "select 1", "json"
        )


@pytest.mark.parametrize(
    ("sql", "limit"), [("DELETE FROM x", 10), ("SELECT 1", 500001)]
)
def test_gateway_puller_rejects_unsafe_sql_and_limit_before_request(sql, limit):
    def unexpected(request):
        pytest.fail(f"Unexpected gateway request: {request.url}")

    with (
        httpx.Client(transport=httpx.MockTransport(unexpected)) as client,
        pytest.raises(ValueError, match="not permitted|row limit"),
    ):
        puller().query_download(
            client, "https://gateway.test", "secret", sql, "json", row_limit=limit
        )


def test_gateway_plugin_polls_and_downloads_empty_dimensions(run_plugin):
    fake = FakeGateway(
        metadata_rows=[metadata_row(1, "dim_empty", "id", 1, "string")],
        stats=PARTITION_HEADER + "\n",
        dimension_rows={"dim_empty": [["id"]]},
    )

    artifact = run_plugin(fake)

    assert artifact.table_count == 1
    assert artifact.task_count == 0
    assert artifact.dimension_values == []
    assert artifact.failures == []
    assert fake.polls == dict.fromkeys(
        ("metadata", "task", "table", "stats", "dim_dim_empty"), 2
    )
    assert fake.formats == [
        ("metadata", "json"),
        ("task", "json"),
        ("table", "xlsx"),
        ("stats", "csv"),
        ("dim_dim_empty", "json"),
    ]


def test_gateway_plugin_handles_dimension_row_limit(run_plugin):
    fake = FakeGateway(
        metadata_rows=[metadata_row(1, "dim_a", "id", 1, "string")],
        stats=PARTITION_HEADER + "\n",
        dimension_rows={"dim_a": [["id"], ["1"], ["2"], ["3"]]},
    )

    artifact = run_plugin(fake, {"dimension_row_limit": 2, "low_cardinality_limit": 1})

    assert artifact.failures == []
    assert fake.limits["dim_dim_a"] == [3]
    assert sorted(value["value"] for value in artifact.dimension_values) == ["1", "2"]


def test_fetch_validates_snapshot_before_returning():
    fake = FakeGateway(
        metadata_rows=[],
        table_rows=[["dimensions", "new_table", "id", "string"]],
    )

    files, counts = run_fetch(fake)

    assert files["任务信息.json"]
    assert files["表信息.xlsx"]
    assert counts["tables"] == 1
    assert counts["failures"] == []


@pytest.mark.parametrize("status_code", [401, 403, 503])
def test_dtb_puller_recognizes_http_authentication_failure(status_code):
    def reply(request):
        return httpx.Response(status_code)

    with (
        httpx.Client(transport=httpx.MockTransport(reply)) as client,
        pytest.raises(ValueError, match="authentication") as error,
    ):
        puller().fetch_dimensions_metadata(client, "https://gateway.test", "secret")
    assert str(status_code) in str(error.value)


def test_authentication_and_timeout_have_distinct_safe_errors():
    def unauthorized(request):
        return httpx.Response(401, text="secret response")

    def timeout(request):
        raise httpx.ReadTimeout("secret request", request=request)

    for handler, expected in ((unauthorized, "401"), (timeout, "timeout")):
        with (
            httpx.Client(transport=httpx.MockTransport(handler)) as client,
            pytest.raises(ValueError, match=expected) as error,
        ):
            puller().fetch_dimensions_metadata(
                client, "https://gateway.test", "private-token"
            )
        assert "private-token" not in str(error.value)
        assert "secret" not in str(error.value)


@pytest.mark.parametrize(
    "payload",
    [
        b"not-json",
        json.dumps({"columns": [], "data": []}).encode(),
        json.dumps(
            {
                "columns": [{"name": name} for name in METADATA_COLUMNS],
                "data": [["not-a-list"]],
            }
        ).encode(),
    ],
)
def test_fetch_rejects_malformed_dimensions_metadata(payload):
    def reply(request):
        if request.url.path == "/async-execute":
            return submit_response()
        if request.url.path == "/result/query-1":
            return poll_response(progress=1.0)
        return httpx.Response(
            200,
            content=payload,
            headers={"content-disposition": 'attachment; filename="metadata.json"'},
        )

    with (
        httpx.Client(transport=httpx.MockTransport(reply)) as client,
        pytest.raises(ValueError),
    ):
        puller().fetch_dimensions_metadata(client, "https://gateway.test", "secret")


def test_dimension_json_preserves_special_values():
    values = ['say "hello",\nworld', "", None]
    fake = FakeGateway(
        metadata_rows=[metadata_row(1, "dim_special", "value", 1, "string")],
        stats=PARTITION_HEADER + "\n",
        dimension_rows={"dim_special": [["value"], *[[v] for v in values]]},
    )
    files, counts = run_fetch(fake, {"layer": "dimensions", "max_tables": 1})
    assert counts["failures"] == []
    rows = [
        json.loads(line)
        for line in files["dimensions/dim_special/current/rows.jsonl"].splitlines()
    ]
    assert len(rows) == len(values)
    assert all({"value": value} in rows for value in values)


def test_missing_statistics_falls_back_to_latest_partition():
    fake = FakeGateway(
        metadata_rows=[metadata_row(1, "dim_a", "day_num", 10001, "string")],
        stats=PARTITION_HEADER + "\n",
        dimension_rows={"dim_a": [["day_num"], ["20261105"]]},
    )
    files, counts = run_fetch(fake, {"layer": "dimensions", "max_tables": 1})
    assert counts["failures"] == []
    meta = json.loads(files["dimensions/dim_a/meta.json"])
    assert meta["latest_partition"] == "20261105"
    assert meta["estimated_rows"] is None
    assert "WHERE day_num = '20261105'" in fake.sqls["dim_dim_a"][-1]
    assert fake.limits["max_dim_a"] == [1]


def test_stale_partition_count_is_reported_without_failing():
    fake = FakeGateway(
        metadata_rows=[metadata_row(1, "dim_a", "day_num", 10001, "string")],
        stats=PARTITION_HEADER
        + "\n"
        + partition_row(1, "dim_a", "day_num=20261105", "4")
        + "\n",
        dimension_rows={"dim_a": [["day_num"], ["20261105"]]},
    )
    files, counts = run_fetch(fake, {"layer": "dimensions", "max_tables": 1})
    assert counts["failures"] == []
    meta = json.loads(files["dimensions/dim_a/meta.json"])
    assert (
        meta["estimated_rows"],
        meta["record_count"],
        meta["row_count_differs"],
    ) == (4, 1, True)


@pytest.mark.parametrize(
    "bad",
    [
        {"columns": [{"name": "id"}], "data": [["a", "b"]]},
        {"columns": [{"type": "VARCHAR"}], "data": [["a"]]},
        {"columns": [{"name": "id"}], "data": {}},
    ],
)
def test_invalid_dimension_json_fails_the_table(bad):
    fake = FakeGateway(
        metadata_rows=[
            metadata_row(1, "dim_bad", "id", 1, "string"),
            metadata_row(2, "dim_good", "id", 1, "string"),
        ],
        stats=PARTITION_HEADER + "\n",
    )
    original = fake._download

    def download(key, format, limit):
        if key == "dim_dim_bad":
            return json.dumps(bad).encode(), "application/json"
        return original(key, format, limit)

    fake._download = download
    _, counts = run_fetch(fake, {"layer": "dimensions", "max_tables": 2})
    assert counts["failures"] == [
        {"table": "dim_bad", "reason": "invalid_dimension_rows"}
    ]


def test_dimension_pull_retries_a_midstream_failure_with_stable_artifacts(run_plugin):
    import yaml

    class InterruptibleGateway(FakeGateway):
        interrupted = False

        def _download(self, key, format, limit):
            if key == "dim_dim_b" and self.interrupted:
                raise httpx.ReadTimeout("fixture download interrupted")
            return super()._download(key, format, limit)

    fake = InterruptibleGateway(
        metadata_rows=[
            metadata_row(1, "dim_a", "id", 1, "string"),
            metadata_row(2, "dim_b", "id", 1, "string"),
        ],
        stats=PARTITION_HEADER + "\n",
        dimension_rows={
            "dim_a": [["id"], ["1"], ["2"], ["3"]],
            "dim_b": [["id"], ["a"], ["b"]],
        },
    )
    params = {"dimension_row_limit": 2, "low_cardinality_limit": 1, "sample_limit": 1}
    expected = run_plugin(fake, params)
    fake.interrupted = True
    partial = run_plugin(fake, params)
    fake.interrupted = False
    retried = run_plugin(fake, params)

    def snapshot_metadata(entity, key):
        return next(
            ext["data"]["dtb_snapshot"][key]
            for ext in entity["nonportable_extensions"]
            if key in ext["data"].get("dtb_snapshot", {})
        )

    assert [(failure.target, failure.reason) for failure in partial.failures] == [
        ("dim_b", "dimension_fetch_failed")
    ]
    partial_model = yaml.safe_load(next(iter(partial.ossie_models.values())))
    assert snapshot_metadata(partial_model, "unobserved_dimension_tables") == [
        {"table": "dim_b", "reason": "dimension_fetch_failed"}
    ]
    assert "本次未取得维值的表：dim_b" in partial_model["ai_context"]["instructions"]
    dim_a = next(
        ds for ds in partial_model["datasets"] if ds["source"] == "dimensions.dim_a"
    )
    observed = snapshot_metadata(dim_a, "dimensions")
    assert observed["rows_observed"] == 2
    assert observed["remote_limit_reached"] is True
    assert observed["remote_truncated"] is True
    assert observed["missing_values"] == "not_observed"
    assert "远端维值已截断" in dim_a["ai_context"]["instructions"]
    assert (
        snapshot_metadata(dim_a["fields"][0], "dimension_values")["display_sampled"]
        is True
    )
    complete_model = yaml.safe_load(next(iter(expected.ossie_models.values())))
    dim_b = next(
        ds for ds in complete_model["datasets"] if ds["source"] == "dimensions.dim_b"
    )
    exact_limit = snapshot_metadata(dim_b, "dimensions")
    assert exact_limit["remote_limit_reached"] is True
    assert exact_limit["remote_truncated"] is False
    assert exact_limit["missing_values"] == "absent_in_scope"
    assert len(partial.dimension_values) == 2
    assert len(retried.dimension_values) == 4
    assert not retried.failures
    assert retried.ossie_models == expected.ossie_models
    assert retried.tasks == expected.tasks
    assert retried.dimension_values == expected.dimension_values
    assert "ORDER BY a.task_id" in fake.sqls["task"][-1]
    assert "ORDER BY 1 LIMIT 3" in fake.sqls["dim_dim_a"][-1]
