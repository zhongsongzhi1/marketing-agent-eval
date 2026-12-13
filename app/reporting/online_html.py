"""把线上质量报告渲染成自包含 HTML。"""

import json
from html import escape

from app.reporting.styles import BASE_CSS


def _e(value) -> str:
    if value is None or value == "":
        return "-"
    return escape(str(value))


def _badge(text: str, kind: str) -> str:
    return f'<span class="badge {kind}">{_e(text)}</span>'


def _pct(rate) -> str:
    if rate in (None, ""):
        return "-"
    try:
        return f"{float(rate) * 100:.1f}%"
    except (TypeError, ValueError):
        return _e(rate)


def _pct_width(rate) -> str:
    try:
        return f"{max(0.0, min(1.0, float(rate))) * 100:.1f}%"
    except (TypeError, ValueError):
        return "0%"


def _status_pill(status: str) -> str:
    css = {"PASS": "pill-pass", "FAIL": "pill-fail", "ERROR": "pill-warn"}.get(
        status, "pill-warn"
    )
    return f'<span class="{css}">{_e(status)}</span>'


def _outcome_pill(outcome: str) -> str:
    css = {"PASSED": "pill-pass", "FAILED": "pill-fail"}.get(outcome, "pill-warn")
    return f'<span class="{css}">{_e(outcome)}</span>'


def _pretty(value) -> str:
    if value is None:
        return "-"
    return escape(json.dumps(value, ensure_ascii=False, indent=2))


def _render_metrics(metrics: list[dict]) -> str:
    if not metrics:
        return "<p class='sub'>时间窗内没有线上评测结果。</p>"
    rows = "".join(
        "<tr>"
        f"<td>{_e(item['metric_name'])}</td>"
        f"<td>{item['passed']}</td>"
        f"<td>{item['failed']}</td>"
        f"<td>{item['error']}</td>"
        f"<td>{_pct(item['pass_rate'])}</td>"
        f"<td><div class='bar'><span style='width:{_pct_width(item['pass_rate'])}'></span></div></td>"
        "</tr>"
        for item in metrics
    )
    return (
        "<table><thead><tr><th>指标</th><th>通过</th><th>失败</th><th>错误</th>"
        "<th>通过率</th><th></th></tr></thead><tbody>"
        + rows
        + "</tbody></table>"
    )


def _render_dimensions(summary: dict) -> str:
    dimension = summary.get("dimension")
    dimensions = summary.get("dimensions") or []
    if not dimension or not dimensions:
        return ""
    rows = "".join(
        "<tr>"
        f"<td>{_e(item['value'])}</td>"
        f"<td>{item['passed']}</td>"
        f"<td>{item['failed']}</td>"
        f"<td>{item['error']}</td>"
        f"<td>{item['total']}</td>"
        f"<td>{_pct(item['pass_rate'])}</td>"
        f"<td><div class='bar'><span style='width:{_pct_width(item['pass_rate'])}'></span></div></td>"
        "</tr>"
        for item in dimensions
    )
    return (
        f"<section><h2>按 {_e(dimension)} 切片</h2>"
        "<table><thead><tr><th>取值</th><th>通过</th><th>失败</th><th>错误</th>"
        "<th>结果数</th><th>通过率</th><th></th></tr></thead><tbody>"
        + rows
        + "</tbody></table></section>"
    )


def _render_daily(daily: list[dict]) -> str:
    if not daily:
        return "<p class='sub'>时间窗内没有可统计的评测日期。</p>"
    rows = "".join(
        "<tr>"
        f"<td>{_e(item['date'])}</td>"
        f"<td>{item['passed']}</td>"
        f"<td>{item['failed']}</td>"
        f"<td>{item['error']}</td>"
        f"<td>{_pct(item['pass_rate'])}</td>"
        f"<td><div class='bar'><span style='width:{_pct_width(item['pass_rate'])}'></span></div></td>"
        "</tr>"
        for item in daily
    )
    return (
        "<table><thead><tr><th>日期</th><th>通过</th><th>失败</th><th>错误</th>"
        "<th>通过率</th><th></th></tr></thead><tbody>"
        + rows
        + "</tbody></table>"
    )


def _render_run(item: dict) -> str:
    failed = item["outcome"] != "PASSED"
    input_desc = " · ".join(
        str(value)
        for value in (
            item["input"].get("product_code"),
            item["input"].get("channel"),
            item["input"].get("target_persona"),
        )
        if value
    )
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
    draft = (
        f"<div class='mono' style='white-space:pre-wrap;margin-top:8px'>{_e(item['draft'])}</div>"
        if item["draft"]
        else "<p class='sub'>没有抓到文案输出</p>"
    )
    return (
        f"<div class='case{' failed' if failed else ''}'>"
        f"<h3>{_e(item['run_code'])}</h3>"
        f"<p class='sub'>{_e(item['created_at'])} · {input_desc or '无输入摘要'}"
        f" · 耗时 {_e(item['duration_ms'])} ms"
        f"{' · trace ' + _e(item['trace_id']) if item['trace_id'] else ''}</p>"
        f"{draft}"
        f"<details open><summary>评测明细与证据</summary>{table}</details>"
        "</div>"
    )


def _render_recent(runs: list[dict]) -> str:
    if not runs:
        return "<p class='sub'>时间窗内没有已评测的线上运行。</p>"
    rows = "".join(
        "<tr>"
        f"<td>{_e(item['run_code'])}</td>"
        f"<td>{_e(item['created_at'])}</td>"
        f"<td>{_outcome_pill(item['outcome'])}</td>"
        f"<td>{_e(', '.join(item['failed_metrics']) or '-')}</td>"
        f"<td>{_e(item['trace_id'])}</td>"
        "</tr>"
        for item in runs
    )
    return (
        "<table><thead><tr><th>运行</th><th>时间</th><th>结论</th><th>失败指标</th>"
        "<th>Trace</th></tr></thead><tbody>"
        + rows
        + "</tbody></table>"
    )


def render_online_report_html(report: dict) -> str:
    summary = report["summary"]
    window = report["window"]
    runs = report["runs"]
    failed_runs = [item for item in runs if item["outcome"] == "FAILED"]

    rate = summary.get("pass_rate")
    try:
        rate_kind = "ok" if rate is not None and float(rate) >= 0.95 else "mid"
    except (TypeError, ValueError):
        rate_kind = "mid"
    if rate is None:
        rate_kind = "neutral"

    window_text = (
        f"{window.get('since') or '不限起点'} ~ {window.get('until') or '至今'}"
    )

    failure_block = (
        "<section><h2>失败运行（优先排查）</h2>"
        + "".join(_render_run(item) for item in failed_runs)
        + "</section>"
        if failed_runs
        else ""
    )

    return f"""<!DOCTYPE html>
<html lang="zh-CN"><head><meta charset="utf-8">
<meta name="viewport" content="width=device-width,initial-scale=1">
<title>线上质量报告</title>
<style>{BASE_CSS}</style></head>
<body><div class="wrap">
<header>
<h1>线上质量报告</h1>
<div class="sub">时间窗 {_e(window_text)} · 生成于 {_e(report['generated_at'])}</div>
<div class="badges">
{_badge('整体通过率 ' + _pct(rate), rate_kind)}
{_badge('已评测运行 ' + str(summary['runs_evaluated']), 'neutral')}
{_badge('失败运行 ' + str(summary['runs_failed']), 'bad' if summary['runs_failed'] else 'neutral')}
{_badge('指标错误 ' + str(summary['error']), 'mid' if summary['error'] else 'neutral')}
</div>
</header>
<div class="cards">
<div class="card"><div class="k">已评测运行</div><div class="v">{summary['runs_evaluated']}</div></div>
<div class="card"><div class="k">通过率</div><div class="v">{_pct(rate)}</div></div>
<div class="card"><div class="k">失败运行</div><div class="v" style="color:var(--fail)">{summary['runs_failed']}</div></div>
<div class="card"><div class="k">评测结果数</div><div class="v">{summary['results_total']}</div></div>
</div>
<section><h2>指标通过率</h2>{_render_metrics(summary['metrics'])}</section>
{_render_dimensions(summary)}
<section><h2>按天走势</h2>{_render_daily(report['daily'])}</section>
{failure_block}
<section><h2>已评测运行（最近 {len(runs)} 条）</h2>{_render_recent(runs)}</section>
<footer>Marketing Agent Evaluation · 线上质量报告为静态文件，可直接归档或发给业务方</footer>
</div></body></html>"""
