"""把评测报告渲染成自包含 HTML（不依赖外部资源，可直接发送或归档）。"""

import json
from html import escape

from app.reporting.styles import BASE_CSS as _CSS


def _e(value) -> str:
    if value is None or value == "":
        return "-"
    return escape(str(value))


def _badge(text: str, kind: str) -> str:
    return f'<span class="badge {kind}">{_e(text)}</span>'


def _gate_badge(gate: str | None, status: str) -> str:
    if gate == "PASSED":
        return _badge("门禁 PASSED", "ok")
    if gate == "BLOCKED":
        return _badge("门禁 BLOCKED", "bad")
    if status == "SUCCESS":
        return _badge("门禁 无结论", "neutral")
    return _badge(f"任务 {status}", "mid")


def _status_pill(status: str) -> str:
    css = {"PASS": "pill-pass", "FAIL": "pill-fail", "ERROR": "pill-warn"}.get(
        status, "pill-warn"
    )
    return f'<span class="{css}">{_e(status)}</span>'


def _pct(rate) -> str:
    if rate in (None, ""):
        return "-"
    try:
        return f"{float(rate) * 100:.1f}%"
    except (TypeError, ValueError):
        return _e(rate)


def _pretty(value) -> str:
    if value is None:
        return "-"
    return escape(json.dumps(value, ensure_ascii=False, indent=2))


def _render_metrics(metrics: list[dict]) -> str:
    if not metrics:
        return "<p class='sub'>本次任务没有产生评测结果。</p>"
    rows = []
    for item in metrics:
        rows.append(
            "<tr>"
            f"<td>{_e(item['metric_name'])}</td>"
            f"<td>{item['passed']}</td>"
            f"<td>{item['failed']}</td>"
            f"<td>{item['error']}</td>"
            f"<td>{_pct(item['pass_rate'])}</td>"
            f"<td><div class='bar'><span style='width:{_pct_width(item['pass_rate'])}'></span></div></td>"
            "</tr>"
        )
    return (
        "<table><thead><tr><th>指标</th><th>通过</th><th>失败</th><th>错误</th>"
        "<th>通过率</th><th></th></tr></thead><tbody>"
        + "".join(rows)
        + "</tbody></table>"
    )


def _pct_width(rate) -> str:
    try:
        return f"{max(0.0, min(1.0, float(rate))) * 100:.1f}%"
    except (TypeError, ValueError):
        return "0%"


def _render_case(item: dict) -> str:
    failed = item["outcome"] == "FAILED"
    result_rows = "".join(
        "<tr>"
        f"<td>{_e(result['metric_name'])}</td>"
        f"<td>{_status_pill(result['status'])}</td>"
        f"<td>{_e(result['score'])}</td>"
        f"<td>{_e(result['evaluator_name'])}/{_e(result['evaluator_type'])}</td>"
        f"<td><details><summary>证据</summary><pre>{_pretty(result['details'])}</pre></details></td>"
        "</tr>"
        for result in item["results"]
    )
    table = (
        "<table><thead><tr><th>指标</th><th>结论</th><th>分数</th><th>评测器</th>"
        "<th>证据</th></tr></thead><tbody>"
        + (result_rows or "<tr><td colspan='5' class='sub'>没有评测结果</td></tr>")
        + "</tbody></table>"
    )
    draft = f"<div class='mono' style='white-space:pre-wrap;margin-top:8px'>{_e(item['draft'])}</div>" if item["draft"] else "<p class='sub'>没有抓到文案输出</p>"
    error = (
        f"<p class='sub'>执行错误：{_e(item['error_message'])}</p>"
        if item["error_message"]
        else ""
    )
    return (
        f"<div class='case{' failed' if failed else ''}'>"
        f"<h3>{_e(item['case_code'])} · {_e(item['case_name'])}</h3>"
        f"<p class='sub'>{_e(item['category'])} · 用例版本 v{_e(item['case_version'])}"
        f" · 执行 {_e(item['run_status'])} · 尝试 {item['attempt_no']}"
        f" · 耗时 {_e(item['duration_ms'])} ms"
        f"{' · trace ' + _e(item['trace_id']) if item['trace_id'] else ''}</p>"
        f"{error}"
        f"{draft}"
        f"<details open><summary>评测明细与证据</summary>{table}</details>"
        "</div>"
    )


def _render_trend(trend: dict | None) -> str:
    if not trend:
        return ""
    verdict = trend.get("verdict")
    kind = {"REGRESSED": "bad", "IMPROVED": "ok"}.get(verdict, "neutral")
    current = trend.get("current") or {}
    baseline = trend.get("baseline")
    if not baseline:
        return (
            "<section><h2>趋势对比</h2>"
            f"<p class='sub'>{_e(trend.get('message'))}</p></section>"
        )

    metric_rows = "".join(
        "<tr>"
        f"<td>{_e(item['metric_name'])}</td>"
        f"<td>{_pct(item['baseline_pass_rate'])}</td>"
        f"<td>{_pct(item['current_pass_rate'])}</td>"
        f"<td>{_e(item['delta'])}</td>"
        "</tr>"
        for item in trend.get("metrics", [])
    )
    new_failures = "".join(
        f"<li><b>{_e(item['case_code'])}</b> · {_e(', '.join(item['failures']))}</li>"
        for item in trend.get("new_failures", [])
    )
    fixed = "".join(
        f"<li><b>{_e(item['case_code'])}</b> · 修复 {_e(', '.join(item['previous_failures']))}</li>"
        for item in trend.get("fixed", [])
    )
    lists = ""
    if new_failures:
        lists += f"<h3 style='font-size:14px;margin:14px 0 6px'>新增失败</h3><ul>{new_failures}</ul>"
    if fixed:
        lists += f"<h3 style='font-size:14px;margin:14px 0 6px'>已修复</h3><ul>{fixed}</ul>"

    return (
        "<section><h2>趋势对比</h2>"
        f"<div class='badges'>{_badge(verdict, kind)}"
        f"{_badge('基线 ' + str(baseline.get('task_code')), 'neutral')}"
        f"{_badge('当前通过率 ' + _pct(current.get('pass_rate')), 'neutral')}"
        f"{_badge('基线通过率 ' + _pct(baseline.get('pass_rate')), 'neutral')}</div>"
        "<table style='margin-top:14px'><thead><tr><th>指标</th><th>基线</th>"
        "<th>当前</th><th>变化</th></tr></thead><tbody>"
        + metric_rows
        + "</tbody></table>"
        f"{lists}</section>"
    )


def render_report_html(report: dict) -> str:
    task = report["task"]
    summary = report["summary"]
    datasets = "、".join(
        f"{item['dataset_code']}@{item['version']}" for item in report["datasets"]
    ) or "-"

    meta = "".join(
        f"<div><b>{label}</b>{_e(value)}</div>"
        for label, value in (
            ("任务编码", task["task_code"]),
            ("评测模式", task["evaluation_mode"]),
            ("Agent 版本", task["agent_version"]),
            ("Workflow Commit", task["workflow_commit"]),
            ("Prompt 版本", task["prompt_version"]),
            ("模型版本", task["model_version"]),
            ("规则版本", task["rule_version"]),
            ("评测器版本", task["evaluator_version"]),
            ("数据集", datasets),
        )
    )

    cases = report["cases"]
    failed_cases = [item for item in cases if item["outcome"] == "FAILED"]
    failure_block = (
        "<section><h2>失败用例（优先排查）</h2>"
        + "".join(_render_case(item) for item in failed_cases)
        + "</section>"
        if failed_cases
        else ""
    )
    all_cases = "".join(_render_case(item) for item in cases) or "<p class='sub'>任务没有用例。</p>"

    try:
        rate_kind = "ok" if float(summary["pass_rate"]) >= 1 else "mid"
    except (TypeError, ValueError):
        rate_kind = "mid"

    return f"""<!DOCTYPE html>
<html lang="zh-CN"><head><meta charset="utf-8">
<meta name="viewport" content="width=device-width,initial-scale=1">
<title>{_e(task['task_code'])} 评测报告</title>
<style>{_CSS}</style></head>
<body><div class="wrap">
<header>
<h1>{_e(task['task_name'])}</h1>
<div class="sub">{_e(task['task_code'])} · 生成于 {_e(report['generated_at'])}</div>
<div class="badges">
{_gate_badge(task['gate_status'], task['status'])}
{_badge('任务 ' + str(task['status']), 'neutral')}
{_badge('通过率 ' + _pct(summary['pass_rate']), rate_kind)}
</div>
<div class="grid" style="margin-top:18px">{meta}</div>
</header>
<div class="cards">
<div class="card"><div class="k">用例总数</div><div class="v">{summary['total_cases']}</div></div>
<div class="card"><div class="k">通过</div><div class="v" style="color:var(--pass)">{summary['passed_cases']}</div></div>
<div class="card"><div class="k">失败</div><div class="v" style="color:var(--fail)">{summary['failed_cases']}</div></div>
<div class="card"><div class="k">Agent 执行失败</div><div class="v">{summary['agent_failed_cases']}</div></div>
</div>
<section><h2>指标通过率</h2>{_render_metrics(report['metrics'])}</section>
{_render_trend(report.get('trend'))}
{failure_block}
<section><h2>全部用例</h2>{all_cases}</section>
<footer>Marketing Agent Evaluation · 该报告为静态文件，可直接归档或作为交付物发送</footer>
</div></body></html>"""
