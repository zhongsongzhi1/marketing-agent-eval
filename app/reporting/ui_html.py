"""只读浏览页面渲染：纯 f-string 拼接自包含 HTML，动态内容一律转义。"""

import json
from datetime import datetime, timedelta, timezone
from html import escape
from urllib.parse import quote

from app.reporting.styles import BASE_CSS

# 复用 BASE_CSS，仅在末尾追加浏览页需要的少量样式
EXTRA_CSS = """
a.badge{text-decoration:none}
td a{color:var(--brand);text-decoration:none}
.pager{display:flex;gap:14px;align-items:center;margin-top:14px;font-size:13px}
.pager a{color:var(--brand);text-decoration:none}
.pager .off{color:var(--muted)}
.filters{display:flex;gap:12px;flex-wrap:wrap;align-items:flex-end;margin-bottom:16px;font-size:13px}
.filters label{display:flex;flex-direction:column;gap:4px;color:var(--muted);font-size:12px}
.filters input,.filters select{padding:5px 8px;border:1px solid var(--line);border-radius:8px;font-size:13px;min-width:150px;background:#fff}
.filters button{padding:6px 14px;border:1px solid var(--brand);background:#fff;color:var(--brand);border-radius:8px;font-size:13px;cursor:pointer}
.filters a{color:var(--muted);text-decoration:none;padding-bottom:6px}
"""

LOCAL_TZ = timezone(timedelta(hours=8))

TASK_SORT_OPTIONS = (
    ("id_desc", "最新创建（ID 倒序）"),
    ("id_asc", "最早创建（ID 正序）"),
    ("created_at_desc", "创建时间倒序"),
    ("created_at_asc", "创建时间正序"),
    ("completed_at_desc", "完成时间倒序"),
    ("completed_at_asc", "完成时间正序"),
)

CASE_SORT_OPTIONS = (
    ("id_asc", "最早创建（ID 正序）"),
    ("id_desc", "最新创建（ID 倒序）"),
    ("created_at_desc", "创建时间倒序"),
    ("created_at_asc", "创建时间正序"),
)

ISSUE_SORT_OPTIONS = (
    ("id_desc", "最新创建（ID 倒序）"),
    ("id_asc", "最早创建（ID 正序）"),
    ("created_at_desc", "创建时间倒序"),
    ("created_at_asc", "创建时间正序"),
)

NAV_LINKS = (
    ("/ui", "总览"),
    ("/ui/tasks", "任务"),
    ("/ui/cases", "用例"),
    ("/ui/issues", "问题"),
    ("/dashboard", "评测看板"),
    ("/online/report", "线上报告"),
)

_BADGE_OK = frozenset({"PASSED", "SUCCESS", "APPROVED", "PASS"})
_BADGE_BAD = frozenset({"FAILED", "FAIL", "REJECTED", "BLOCKED"})
_BADGE_MID = frozenset({"PENDING", "RUNNING", "REVIEW", "ANALYZING"})


def _e(value) -> str:
    """展示用转义：空值统一显示为 -。"""

    return "-" if value is None or value == "" else escape(str(value))


def _dt(value) -> str:
    """时间统一转为北京时间展示；非时间类型退化为普通转义展示。"""

    if not isinstance(value, datetime):
        return _e(value)
    if value.tzinfo is None:
        value = value.replace(tzinfo=timezone.utc)
    return value.astimezone(LOCAL_TZ).strftime("%Y-%m-%d %H:%M:%S")


def _badge(status) -> str:
    """状态徽章：按结论语义复用 ok/bad/mid/neutral 四种样式。"""

    if status is None or status == "":
        return '<span class="badge neutral">-</span>'
    key = str(status).upper()
    if key in _BADGE_OK:
        cls = "ok"
    elif key in _BADGE_BAD:
        cls = "bad"
    elif key in _BADGE_MID:
        cls = "mid"
    else:
        cls = "neutral"
    return f'<span class="badge {cls}">{escape(str(status))}</span>'


def _json_block(value) -> str:
    """JSON 内容美化后转义，避免原始结构直接注入页面。"""

    if value is None:
        return "<pre>-</pre>"
    try:
        text = json.dumps(value, ensure_ascii=False, indent=2, default=str)
    except (TypeError, ValueError):
        text = str(value)
    return f"<pre>{escape(text)}</pre>"


def _json_details(label: str, value) -> str:
    """表格内联 JSON：折叠展示，避免撑破列表。"""

    if not value:
        return "-"
    return f"<details><summary>{escape(label)}</summary>{_json_block(value)}</details>"


def _table(headers: list[str], rows: list[list[str]]) -> str:
    head = "".join(f"<th>{escape(str(item))}</th>" for item in headers)
    body = "".join("<tr>" + "".join(f"<td>{cell}</td>" for cell in row) + "</tr>" for row in rows)
    if not body:
        body = f'<tr><td colspan="{len(headers)}" class="sub">暂无数据</td></tr>'
    return f"<table><thead><tr>{head}</tr></thead><tbody>{body}</tbody></table>"


def _grid(items: list[tuple[str, str]]) -> str:
    """键值网格，值需为已转义好的 HTML 片段。"""

    return '<div class="grid">' + "".join(
        f"<div><b>{escape(label)}</b>{value}</div>" for label, value in items
    ) + "</div>"


def _query(params: dict, offset: int, limit: int) -> str:
    """拼装分页查询串，保留当前过滤条件。"""

    items = [(k, v) for k, v in params.items() if v is not None and v != ""]
    items.extend([("limit", limit), ("offset", offset)])
    return "&".join(f"{quote(str(k))}={quote(str(v))}" for k, v in items)


def _sort_value(value: str | None, options: tuple, default: str) -> str:
    """非法排序参数回退默认值，保证下拉框与实际排序一致。"""

    valid = {key for key, _ in options}
    return value if value in valid else default


def _pager(
    base: str, params: dict, limit: int, offset: int, total: int | None = None
) -> str:
    prev = (
        f'<a href="{base}?{_query(params, max(offset - limit, 0), limit)}">上一页</a>'
        if offset > 0
        else '<span class="off">上一页</span>'
    )
    has_next = offset + limit < total if total is not None else True
    nxt = (
        f'<a href="{base}?{_query(params, offset + limit, limit)}">下一页</a>'
        if has_next
        else '<span class="off">下一页</span>'
    )
    summary = f"共 {int(total)} 条 · " if total is not None else ""
    return (
        f'<div class="pager">{prev}'
        f'<span class="off">{summary}偏移 {offset} · 每页 {limit}</span>'
        f"{nxt}</div>"
    )


def _filters(
    action: str,
    fields: list[tuple[str, str]],
    current: dict,
    limit: int,
    selects: list[tuple[str, str, tuple]] | None = None,
) -> str:
    inputs = "".join(
        f'<label>{escape(label)}<input type="text" name="{escape(name)}" value="{escape(str(current.get(name) or ""))}"></label>'
        for name, label in fields
    )
    select_html = ""
    for name, label, options in selects or []:
        selected = str(current.get(name) or "")
        opts = "".join(
            f'<option value="{escape(value)}"{" selected" if value == selected else ""}>'
            f"{escape(text)}</option>"
            for value, text in options
        )
        select_html += (
            f'<label>{escape(label)}<select name="{escape(name)}">{opts}</select></label>'
        )
    return (
        f'<form class="filters" method="get" action="{action}">{inputs}{select_html}'
        f'<input type="hidden" name="limit" value="{limit}">'
        '<button type="submit">筛选</button>'
        f'<a href="{action}">重置</a></form>'
    )


def _page(title: str, subtitle: str, body: str) -> str:
    """页面骨架：subtitle 传纯文本（内部统一转义），body 传已转义的 HTML 片段。"""

    nav = "".join(
        f'<a class="badge neutral" href="{href}">{escape(label)}</a>' for href, label in NAV_LINKS
    )
    return f"""<!DOCTYPE html>
<html lang="zh-CN"><head><meta charset="utf-8"><meta name="viewport" content="width=device-width,initial-scale=1">
<title>{escape(title)}</title><style>{BASE_CSS}{EXTRA_CSS}</style></head>
<body><div class="wrap"><header><h1>{escape(title)}</h1>
<div class="sub">{escape(subtitle)}</div>
<div class="badges">{nav}</div></header>
{body}
<footer>Marketing Agent Evaluation · 服务端渲染的只读浏览页面 · 时间均为北京时间（UTC+8）</footer>
</div></body></html>"""


def render_overview(counts: dict) -> str:
    """总览页：四类实体计数与三个列表入口。"""

    cards = (
        ("任务数", counts.get("tasks", 0)),
        ("用例数", counts.get("cases", 0)),
        ("问题数", counts.get("issues", 0)),
        ("数据集数", counts.get("datasets", 0)),
    )
    card_html = "".join(
        f'<div class="card"><div class="k">{escape(label)}</div><div class="v">{int(value)}</div></div>'
        for label, value in cards
    )
    body = "".join(
        [
            f'<div class="cards">{card_html}</div>',
            '<section><h2>快速入口</h2><div class="badges">'
            '<a class="badge neutral" href="/ui/tasks">任务列表</a>'
            '<a class="badge neutral" href="/ui/cases">用例列表</a>'
            '<a class="badge neutral" href="/ui/issues">问题列表</a>'
            "</div></section>",
            '<section><h2>说明</h2><div class="sub">本组页面只读消费已有数据，'
            "不提供任何创建、修改或删除操作。</div></section>",
        ]
    )
    return _page("评测浏览", "任务 / 用例 / 问题的只读视图", body)


def render_task_list(
    tasks: list,
    *,
    keyword: str | None,
    status: str | None,
    evaluation_mode: str | None,
    sort: str,
    total: int,
    limit: int,
    offset: int,
) -> str:
    """任务列表：支持关键字搜索、状态与评测模式过滤、排序与总数。"""

    rows = [
        [
            _e(task.id),
            f'<a href="/ui/tasks/{task.id}">{escape(str(task.task_code))}</a>',
            _e(task.task_name),
            _e(task.evaluation_mode),
            _badge(task.status),
            _badge(task.gate_status),
            f"{_e(task.total_cases)} / {_e(task.success_cases)} / {_e(task.passed_cases)}",
            _dt(task.created_at),
        ]
        for task in tasks
    ]
    current = {
        "q": keyword,
        "status": status,
        "evaluation_mode": evaluation_mode,
        "sort": _sort_value(sort, TASK_SORT_OPTIONS, "id_desc"),
    }
    body = (
        "<section><h2>任务列表</h2>"
        + _filters(
            "/ui/tasks",
            [("q", "关键字"), ("status", "状态"), ("evaluation_mode", "评测模式")],
            current,
            limit,
            selects=[("sort", "排序", TASK_SORT_OPTIONS)],
        )
        + _table(
            ["ID", "task_code", "task_name", "evaluation_mode", "status", "gate_status", "总数 / 成功 / 通过", "created_at"],
            rows,
        )
        + _pager("/ui/tasks", current, limit, offset, total)
        + "</section>"
    )
    return _page("任务浏览", f"共 {int(total)} 条任务，本页展示 {len(tasks)} 条", body)


def _case_run_section(
    task,
    case_runs: list,
    case_info: dict,
    agent_runs: dict,
    results_by_run: dict,
) -> str:
    """任务执行明细：Case Run 一览与逐条评测结果、Agent 输出。"""

    if not case_runs:
        return "<section><h2>执行明细</h2><div class=\"sub\">暂无 Case Run</div></section>"

    rows = []
    for case_run in case_runs:
        info = case_info.get(case_run.case_version_id)
        case_cell = (
            f'<a href="/ui/cases/{int(info["case_id"])}">{escape(str(info["case_code"]))}</a>'
            if info
            else "-"
        )
        results = results_by_run.get(case_run.id, [])
        failed = sum(1 for item in results if item.status in ("FAIL", "ERROR"))
        result_cell = (
            f"{len(results)} 项" + (f" · {failed} 失败" if failed else "")
            if results
            else "-"
        )
        agent_run = agent_runs.get(case_run.id)
        agent_cell = (
            f"#{int(agent_run.id)} {_badge(agent_run.status)}" if agent_run else "-"
        )
        error_cell = "-"
        if case_run.error_code or case_run.error_message:
            error_cell = _e(
                ": ".join(
                    str(part)
                    for part in (case_run.error_code, case_run.error_message)
                    if part
                )
            )
        rows.append(
            [
                _e(case_run.id),
                case_cell,
                _e(info["version"]) if info else "-",
                _badge(case_run.run_status),
                agent_cell,
                _e(result_cell),
                _e(case_run.duration_ms),
                error_cell,
                _dt(case_run.completed_at),
            ]
        )

    blocks = []
    for case_run in case_runs:
        info = case_info.get(case_run.case_version_id)
        title = f"Case Run #{int(case_run.id)}"
        if info:
            title += f" · {info['case_code']} v{info['version']}"
        parts = [f'<div class="case"><h3>{escape(title)}</h3>']
        agent_run = agent_runs.get(case_run.id)
        if agent_run is not None:
            parts.append(
                _grid(
                    [
                        ("agent_run_id", _e(agent_run.id)),
                        ("status", _badge(agent_run.status)),
                        ("trace_id", _e(agent_run.trace_id)),
                        ("duration_ms", _e(agent_run.duration_ms)),
                        ("error_message", _e(agent_run.error_message)),
                    ]
                )
            )
            if agent_run.output_data:
                parts.append(
                    "<details><summary>Agent 输出</summary>"
                    + _json_block(agent_run.output_data)
                    + "</details>"
                )
        results = results_by_run.get(case_run.id, [])
        result_rows = [
            [
                _e(item.metric_name),
                _e(item.evaluator_name),
                _e(item.evaluator_type),
                _badge(item.status),
                _e(item.score),
                _json_details("查看", item.details),
                _dt(item.created_at),
            ]
            for item in results
        ]
        if result_rows:
            parts.append(
                _table(
                    ["metric_name", "evaluator_name", "evaluator_type", "status", "score", "details", "created_at"],
                    result_rows,
                )
            )
        else:
            parts.append('<div class="sub">暂无评测结果</div>')
        parts.append("</div>")
        blocks.append("".join(parts))

    truncated = ""
    if task.total_cases and len(case_runs) < task.total_cases:
        truncated = (
            f'<div class="sub">仅展示前 {len(case_runs)} 条，任务共 {int(task.total_cases)} 条</div>'
        )
    return (
        "<section><h2>执行明细</h2>"
        + truncated
        + _table(
            ["case_run_id", "用例", "版本", "run_status", "agent_run", "评测结果", "耗时(ms)", "错误", "completed_at"],
            rows,
        )
        + "<h2>评测结果明细</h2>"
        + "".join(blocks)
        + "</section>"
    )


def render_task_detail(
    task,
    *,
    case_runs: list | None = None,
    case_info: dict | None = None,
    agent_runs: dict | None = None,
    results_by_run: dict | None = None,
) -> str:
    """任务详情：元数据、聚合计数、配置快照与执行明细。"""

    meta = [
        ("task_code", _e(task.task_code)),
        ("task_name", _e(task.task_name)),
        ("evaluation_mode", _e(task.evaluation_mode)),
        ("status", _badge(task.status)),
        ("gate_status", _badge(task.gate_status)),
        ("agent_version", _e(task.agent_version)),
        ("workflow_commit", _e(task.workflow_commit)),
        ("prompt_version", _e(task.prompt_version)),
        ("model_version", _e(task.model_version)),
        ("rule_version", _e(task.rule_version)),
        ("evaluator_version", _e(task.evaluator_version)),
        ("created_by", _e(task.created_by)),
        ("created_at", _dt(task.created_at)),
        ("started_at", _dt(task.started_at)),
        ("completed_at", _dt(task.completed_at)),
    ]
    stats = (
        ("total_cases", task.total_cases),
        ("success_cases", task.success_cases),
        ("failed_cases", task.failed_cases),
        ("passed_cases", task.passed_cases),
    )
    card_html = "".join(
        f'<div class="card"><div class="k">{escape(label)}</div><div class="v">{_e(value)}</div></div>'
        for label, value in stats
    )
    body = "".join(
        [
            f"<section><h2>任务信息</h2>{_grid(meta)}"
            f'<div class="badges"><a class="badge neutral" href="/tasks/{int(task.id)}/report">查看 HTML 报告</a></div>'
            "</section>",
            f'<section><h2>执行统计</h2><div class="cards">{card_html}</div></section>',
            _case_run_section(
                task,
                case_runs or [],
                case_info or {},
                agent_runs or {},
                results_by_run or {},
            ),
            f"<section><h2>配置快照</h2>{_json_block(task.config_snapshot)}</section>",
        ]
    )
    return _page("任务详情", f"任务 #{task.id} · {task.task_name}", body)


def render_case_list(
    items: list,
    *,
    keyword: str | None,
    category: str | None,
    status: str | None,
    approval_status: str | None,
    sort: str,
    total: int,
    limit: int,
    offset: int,
) -> str:
    """用例列表：每行附带最新版本号与审核状态。"""

    rows = []
    for case, latest in items:
        rows.append(
            [
                _e(case.id),
                f'<a href="/ui/cases/{case.id}">{escape(str(case.case_code))}</a>',
                _e(case.case_name),
                _e(case.category),
                _badge(case.status),
                _e(latest.version) if latest is not None else "-",
                _badge(latest.approval_status) if latest is not None else _badge(None),
                _dt(case.created_at),
            ]
        )
    current = {
        "q": keyword,
        "category": category,
        "status": status,
        "approval_status": approval_status,
        "sort": _sort_value(sort, CASE_SORT_OPTIONS, "id_asc"),
    }
    body = (
        "<section><h2>用例列表</h2>"
        + _filters(
            "/ui/cases",
            [
                ("q", "关键字"),
                ("category", "分类"),
                ("status", "状态"),
                ("approval_status", "审核状态"),
            ],
            current,
            limit,
            selects=[("sort", "排序", CASE_SORT_OPTIONS)],
        )
        + _table(
            ["ID", "case_code", "case_name", "category", "status", "最新版本", "审核状态", "created_at"],
            rows,
        )
        + _pager("/ui/cases", current, limit, offset, total)
        + "</section>"
    )
    return _page("用例浏览", f"共 {int(total)} 条用例，本页展示 {len(items)} 条", body)


def render_case_detail(case, versions: list) -> str:
    """用例详情：主体信息与全部版本内容。"""

    meta = [
        ("case_code", _e(case.case_code)),
        ("case_name", _e(case.case_name)),
        ("category", _e(case.category)),
        ("status", _badge(case.status)),
        ("created_at", _dt(case.created_at)),
        ("updated_at", _dt(case.updated_at)),
    ]
    blocks = []
    for version in versions:
        header = _grid(
            [
                ("version", _e(version.version)),
                ("source", _e(version.source)),
                ("approval_status", _badge(version.approval_status)),
                ("approved_by", _e(version.approved_by)),
                ("approved_at", _dt(version.approved_at)),
                ("created_by", _e(version.created_by)),
                ("created_at", _dt(version.created_at)),
            ]
        )
        content = (
            "<details><summary>版本内容</summary>"
            '<div class="sub">input_data</div>' + _json_block(version.input_data)
            + '<div class="sub">expected_facts</div>' + _json_block(version.expected_facts)
            + '<div class="sub">evaluation_specs</div>' + _json_block(version.evaluation_specs)
            + "</details>"
        )
        blocks.append(f'<div class="case"><h3>版本 {_e(version.version)}</h3>{header}{content}</div>')
    version_html = "".join(blocks) or '<div class="sub">暂无数据</div>'
    body = "".join(
        [
            f"<section><h2>用例信息</h2>{_grid(meta)}</section>",
            f"<section><h2>版本历史（{len(versions)} 个）</h2>{version_html}</section>",
        ]
    )
    return _page("用例详情", f"用例 #{case.id} · {case.case_name}", body)


def render_issue_list(
    issues: list,
    *,
    keyword: str | None,
    status: str | None,
    severity: str | None,
    business_issue_type: str | None,
    sort: str,
    total: int,
    limit: int,
    offset: int,
) -> str:
    """问题列表：支持关键字搜索、状态、严重度与业务类型过滤、排序与总数。"""

    rows = [
        [
            _e(issue.id),
            f'<a href="/ui/issues/{issue.id}">{escape(str(issue.issue_code))}</a>',
            _e(issue.title),
            _e(issue.business_issue_type),
            _badge(issue.severity),
            _badge(issue.status),
            _e(issue.confirmed_root_cause),
            _dt(issue.created_at),
        ]
        for issue in issues
    ]
    current = {
        "q": keyword,
        "status": status,
        "severity": severity,
        "business_issue_type": business_issue_type,
        "sort": _sort_value(sort, ISSUE_SORT_OPTIONS, "id_desc"),
    }
    body = (
        "<section><h2>问题列表</h2>"
        + _filters(
            "/ui/issues",
            [
                ("q", "关键字"),
                ("status", "状态"),
                ("severity", "严重度"),
                ("business_issue_type", "业务类型"),
            ],
            current,
            limit,
            selects=[("sort", "排序", ISSUE_SORT_OPTIONS)],
        )
        + _table(
            ["ID", "issue_code", "title", "business_issue_type", "severity", "status", "confirmed_root_cause", "created_at"],
            rows,
        )
        + _pager("/ui/issues", current, limit, offset, total)
        + "</section>"
    )
    return _page("问题浏览", f"共 {int(total)} 条问题，本页展示 {len(issues)} 条", body)


def render_issue_detail(issue, analyses: list, evidence: list, issue_cases: list) -> str:
    """问题详情：根因分析、证据与关联用例三个区块。"""

    meta = [
        ("issue_code", _e(issue.issue_code)),
        ("title", _e(issue.title)),
        ("business_issue_type", _e(issue.business_issue_type)),
        ("severity", _badge(issue.severity)),
        ("status", _badge(issue.status)),
        ("confirmed_root_cause", _e(issue.confirmed_root_cause)),
        ("assignee", _e(issue.assignee)),
        ("source_type", _e(issue.source_type)),
        ("source_run_id", _e(issue.source_run_id)),
        ("created_at", _dt(issue.created_at)),
        ("updated_at", _dt(issue.updated_at)),
    ]
    analysis_rows = [
        [
            _e(item.analysis_method),
            _e(item.confirmed_cause),
            _e(item.confidence),
            _json_details("查看", item.candidate_causes),
            _e(item.analysis_summary),
            _e(item.reviewer),
            _dt(item.created_at),
        ]
        for item in analyses
    ]
    evidence_rows = [
        [
            _e(item.evidence_type),
            _e(item.evidence_source),
            _e(item.trace_id),
            _json_details("查看", item.expected_value),
            _json_details("查看", item.actual_value),
            _json_details("查看", item.evidence_content),
        ]
        for item in evidence
    ]
    case_rows = [
        [
            f'<a href="/ui/cases/{item.case_id}">用例 #{int(item.case_id)}</a>',
            _e(item.case_version_id),
            _e(item.relation_type),
        ]
        for item in issue_cases
    ]
    body = "".join(
        [
            f"<section><h2>问题信息</h2>{_grid(meta)}"
            '<div class="sub" style="margin-top:12px;white-space:pre-wrap">'
            + _e(issue.description)
            + "</div></section>",
            "<section><h2>根因分析</h2>"
            + _table(
                ["analysis_method", "confirmed_cause", "confidence", "candidate_causes", "analysis_summary", "reviewer", "created_at"],
                analysis_rows,
            )
            + "</section>",
            "<section><h2>证据</h2>"
            + _table(
                ["evidence_type", "evidence_source", "trace_id", "expected_value", "actual_value", "evidence_content"],
                evidence_rows,
            )
            + "</section>",
            "<section><h2>关联用例</h2>"
            + _table(["case_id", "case_version_id", "relation_type"], case_rows)
            + "</section>",
        ]
    )
    return _page("问题详情", f"问题 #{issue.id} · {issue.title}", body)


def render_not_found(message: str, *, back_href: str = "/ui", back_text: str = "返回总览") -> str:
    """404 页面：只给一句说明与返回链接，不抛出未处理异常。"""

    body = (
        f'<section><h2>对象不存在</h2><div class="sub">{_e(message)}</div>'
        f'<div class="badges"><a class="badge neutral" href="{escape(back_href)}">{escape(back_text)}</a></div>'
        "</section>"
    )
    return _page("未找到", "请求的记录不存在或已被删除", body)
