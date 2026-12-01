#!/usr/bin/env python3
"""查询 dev 验收状态，并在取得授权后执行受控写入。"""

import argparse
import json
import os
import re
import sys
import time
from pathlib import Path
from urllib.error import HTTPError
from urllib.parse import urlencode, urlsplit
from urllib.request import HTTPRedirectHandler, ProxyHandler, Request, build_opener

DEFAULT_URL = "http://172.16.242.124:31630"
# fmt: off
CONFIGS = {
    "discovery-config": (
        "discovery-config",
        (
            "preset", "source_table", "sql_column", "status_column", "time_column",
            "database_column", "caller_column", "dialect_column", "success_statuses",
            "extra_filters", "exclude_sources", "lookback_days", "max_queries",
            "min_frequency", "max_fk_candidates", "sample_limit", "min_inclusion_ratio",
            "fetch_timeout_seconds", "probe_timeout_seconds", "probe_concurrency",
            "provider_id", "model", "schedule_cron", "timezone", "schedule_enabled",
        ),
    ),
    "evolution-config": (
        "evolution/config",
        (
            "enabled", "trace_source_plugin", "trace_source_parameters", "schedule_cron",
            "timezone", "evolution_provider_id", "evolution_model", "max_traces_per_run",
        ),
    ),
}
RUN_STATUS = {
    "discovery": {"completed", "partial", "failed", "incomplete"},
    "evolution": {"succeeded", "failed", "incomplete"},
}
STOP_REASONS = {
    "interrupted", "no_conversations", "scan_incomplete", "no_traces", "no_new_traces",
    "no_content", "no_proposals", "completed", "config_error", "error",
}
PUBLIC_SUMMARIES = (
    "时间窗内没有对话追踪记录。",
    "追踪记录没有可用对话内容，可检查 langfuse_capture_content 设置。",
    "大模型未返回提案。",
)
RUN_COUNTS = (
    "queries_fetched", "templates_clustered", "templates_synthesized", "candidates_recalled",
    "candidates_probed", "fk_candidates_probed", "candidates_passed", "fk_candidates_verified",
    "candidates_skipped", "candidates_failed", "proposals_created", "proposals_merged",
    "duplicates_skipped", "l1_rejected", "eval_drafts_created", "traces_fetched", "trace_total",
    "no_content_count", "conversations_after_filter", "proposals_generated",
)
PROPOSAL_STATUSES = {"pending", "applying", "approved", "auto_applied", "rejected", "reverting", "reverted", "failed"}
# fmt: on
SOURCES = {"manual", "feedback", "mcp", "discovery", "evolution"}
TARGETS = {"document", "override", "ossie"}
PATCH_SECTIONS = ("tables", "fields", "relationships", "metrics")
POLL_SECONDS = 2
RUN_TIMEOUT = 1200
REQUEST_TIMEOUT = 15


class AcceptanceError(Exception):
    pass


class ArgumentParser(argparse.ArgumentParser):
    def __init__(self, *args, **kwargs):
        super().__init__(*args, allow_abbrev=False, **kwargs)

    def error(self, _message):
        self.exit(2, "参数无效，请查看 --help。\n")


class NoRedirect(HTTPRedirectHandler):
    def redirect_request(self, *args, **kwargs):
        return None


class API:
    def __init__(self, base_url, project, token):
        url = urlsplit(base_url)
        if (
            url.scheme not in {"http", "https"}
            or not url.hostname
            or (url.username is not None or url.query or url.fragment)
        ):
            raise AcceptanceError("基地址须为不含凭据、查询参数和片段的 HTTP(S) 地址。")
        if not re.fullmatch(r"[A-Za-z0-9_-]+", project):
            raise AcceptanceError("项目 ID 无效。")
        self.base_url = base_url.rstrip("/")
        self.project = project
        self.project_path = f"/api/v1/projects/{project}"
        self.query = "?" + urlencode({"project": project})
        self.token = token
        self.opener = build_opener(ProxyHandler({}), NoRedirect())

    def log(self, message, *, file=sys.stderr):
        print(message.replace(self.token, "[已隐藏]"), file=file, flush=True)

    def request(self, method, path, body=None, *, action=None, timeout=REQUEST_TIMEOUT):
        data = None if body is None else json.dumps(body, allow_nan=False).encode()
        request = Request(
            self.base_url + path,
            data=data,
            headers={
                "Authorization": f"Bearer {self.token}",
                "Content-Type": "application/json",
            },
            method=method,
        )
        if method != "GET":
            self.log(f"将执行的写操作：{action}")
        try:
            with self.opener.open(request, timeout=timeout) as response:
                return json.load(response)
        except HTTPError as exc:
            exc.close()
            raise AcceptanceError(f"接口请求失败（HTTP {exc.code}）。") from None
        except (OSError, ValueError):
            raise AcceptanceError("接口连接失败、超时或响应不是有效 JSON。") from None


def object_data(value):
    if not isinstance(value, dict):
        raise AcceptanceError("预期 JSON 对象。")
    return value


def contains_token(value, token):
    encoded_token = json.dumps(token, ensure_ascii=False)[1:-1]
    return encoded_token in json.dumps(value, ensure_ascii=False)


def snapshot(api, args):
    config = {"project": api.project}
    for name, (path, keys) in CONFIGS.items():
        view = object_data(api.request("GET", f"{api.project_path}/{path}"))
        config[name] = {key: view[key] for key in keys if key in view}
    if contains_token(config, api.token):
        raise AcceptanceError("快照包含令牌，已停止保存。")
    data = json.dumps(config, ensure_ascii=False, indent=2, allow_nan=False) + "\n"
    flags = os.O_WRONLY | os.O_CREAT | os.O_EXCL
    with os.fdopen(os.open(args.out, flags, 0o600), "w", encoding="utf-8") as file:
        file.write(data)


def restore(api, args):
    config = object_data(json.loads(args.backup.read_text(encoding="utf-8")))
    if config.get("project") != api.project or contains_token(config, api.token):
        raise AcceptanceError("快照项目不匹配或包含令牌。")
    updates = []
    for name, (suffix, keys) in CONFIGS.items():
        body = object_data(config.get(name))
        if not body or body.keys() - set(keys):
            raise AcceptanceError("快照缺少配置，或包含不可回写字段。")
        path = f"{api.project_path}/{suffix}"
        current = object_data(api.request("GET", path))
        if (
            name == "evolution-config"
            and "trace_source_plugin" in body
            and (body["trace_source_plugin"] != current.get("trace_source_plugin"))
        ):
            raise AcceptanceError("追踪源插件已变化，请由维护者恢复插件及其凭据。")
        changed = sorted(key for key in body if key not in current or body[key] != current[key])
        updates.append((path, body, f"恢复 {name}，有差异的键 {', '.join(changed) or '无'}"))
    for path, body, action in updates:
        api.request("PUT", path, body, action=action)


def safe_id(api, value):
    if (
        not isinstance(value, str)
        or api.token in value
        or not re.fullmatch(r"[A-Za-z0-9_-]{1,64}", value)
    ):
        raise AcceptanceError("接口返回了无效 ID。")
    return value


def run(api, args):
    path = f"{api.project_path}/{args.kind}/runs"
    body = object_data(json.loads(args.body))
    result = object_data(api.request("POST", path, body, action=f"触发 {args.kind} 运行"))
    run_id = safe_id(api, result.get("id"))
    deadline = time.monotonic() + RUN_TIMEOUT
    while result.get("status") in ("accepted", "running"):
        remaining = deadline - time.monotonic()
        if remaining <= POLL_SECONDS:
            raise AcceptanceError(f"轮询超时，请按 run id={run_id} 续查。")
        time.sleep(POLL_SECONDS)
        try:
            timeout = min(REQUEST_TIMEOUT, max(0.001, deadline - time.monotonic()))
            result = object_data(api.request("GET", f"{path}/{run_id}", timeout=timeout))
        except AcceptanceError as exc:
            raise AcceptanceError(f"{exc} 请按 run id={run_id} 续查。") from None

    status = result.get("status")
    if not isinstance(status, str) or status not in RUN_STATUS[args.kind]:
        raise AcceptanceError(f"运行返回未知状态，run id={run_id}。")
    data = {"id": run_id, "status": status}
    reason = result.get("stop_reason")
    if isinstance(reason, str) and reason in STOP_REASONS:
        data["stop_reason"] = reason
    data.update({key: result[key] for key in RUN_COUNTS if type(result.get(key)) is int})
    for key in ("error", "summary"):
        message = result.get(key)
        if message:
            # 只保留已知固定消息，自由文本可能包含敏感内容。
            data[key] = (message if message in PUBLIC_SUMMARIES else "[详情已省略]")[:200]
    api.log(json.dumps(data, ensure_ascii=False), file=sys.stdout)
    if status in {"failed", "incomplete"}:
        raise AcceptanceError(f"运行未成功完成，run id={run_id}。")


def proposals(api, args):
    path = "/api/v1/corrections"
    result = api.request("GET", path + api.query)
    items = result.get("items") if isinstance(result, dict) else result
    if not isinstance(items, list):
        raise AcceptanceError("接口未返回提案列表。")
    for item in items:
        item = object_data(item)
        status, source, target = (item.get(key) for key in ("status", "source", "target_kind"))
        if args.status is not None and status != args.status:
            continue
        if args.source is not None and source != args.source:
            continue
        proposal_id = safe_id(api, item.get("id"))
        patch = object_data(item.get("structured_patch") or {})
        count = sum(len(object_data(patch.get(section) or {})) for section in PATCH_SECTIONS)
        row = {
            "id": proposal_id[:8],
            "status": status if isinstance(status, str) and status in PROPOSAL_STATUSES else None,
            "source": source if isinstance(source, str) and source in SOURCES else None,
            "target_kind": target if isinstance(target, str) and target in TARGETS else None,
            "coverage_keys": count,
        }
        api.log(json.dumps(row, ensure_ascii=False), file=sys.stdout)
        if args.reject_all_pending and status == "pending":
            api.request(
                "POST",
                f"{path}/{proposal_id}/reject{api.query}",
                action=f"拒绝待批提案 {proposal_id[:8]}",
            )


def main():
    parser = ArgumentParser(description=__doc__)
    parser.add_argument("--base-url", help="接口地址，默认取 DATAAGENT_BASE_URL 或 dev 地址")
    parser.add_argument("--project", default="default", help="项目 ID，默认 default")
    commands = parser.add_subparsers(dest="command", required=True)
    snap = commands.add_parser("snapshot", help="以新文件保存两份可恢复配置")
    snap.add_argument("--out", required=True, type=Path, help="快照输出文件")
    snap.set_defaults(handler=snapshot)
    rest = commands.add_parser("restore", help="回写快照中的两份配置")
    rest.add_argument("--from", dest="backup", required=True, type=Path, help="快照文件")
    rest.add_argument("--yes", action="store_true", help="确认已取得恢复授权")
    rest.set_defaults(handler=restore)
    trigger = commands.add_parser("run", help="触发运行并轮询到终态")
    trigger.add_argument("kind", choices=RUN_STATUS)
    trigger.add_argument(
        "--body", default="{}", help="JSON 对象，演化支持 since/until/max_traces/provider_id/model"
    )
    trigger.set_defaults(handler=run)
    listing = commands.add_parser("proposals", help="列出提案及覆盖键数量")
    listing.add_argument("--status", help="按状态过滤")
    listing.add_argument("--source", help="按来源过滤")
    listing.add_argument("--reject-all-pending", action="store_true", help="拒绝匹配的待批提案")
    listing.add_argument("--yes", action="store_true", help="确认已取得拒绝授权")
    listing.set_defaults(handler=proposals)
    args = parser.parse_args()
    token = os.environ.get("DATAAGENT_TOKEN", "").strip()
    if not token:
        print("缺少环境变量 DATAAGENT_TOKEN。", file=sys.stderr)
        return 1
    try:
        if (args.command == "restore" or getattr(args, "reject_all_pending", False)) and not args.yes:
            raise AcceptanceError("写操作需要维护者授权及 --yes 确认。")
        api = API(
            args.base_url or os.environ.get("DATAAGENT_BASE_URL") or DEFAULT_URL,
            args.project,
            token,
        )
        return args.handler(api, args) or 0
    except AcceptanceError as exc:
        print(str(exc).replace(token, "[已隐藏]"), file=sys.stderr)
    except (OSError, ValueError):
        print("文件、地址或 JSON 无效，或文件无法读写。", file=sys.stderr)
    except KeyboardInterrupt:
        print("操作已中断。", file=sys.stderr)
    return 1


if __name__ == "__main__":
    sys.exit(main())
