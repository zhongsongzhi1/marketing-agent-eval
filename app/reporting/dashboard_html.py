"""把看板数据渲染成自包含 HTML。"""

from html import escape
from app.reporting.styles import BASE_CSS


def _e(value) -> str:
    return "-" if value is None or value == "" else escape(str(value))


def _pct(rate) -> str:
    try:
        return f"{float(rate) * 100:.1f}%"
    except (TypeError, ValueError):
        return "-"


def _table(headers: list[str], rows: list[list]) -> str:
    head = "".join(f"<th>{escape(h)}</th>" for h in headers)
    body = "".join("<tr>" + "".join(f"<td>{_e(cell)}</td>" for cell in row) + "</tr>" for row in rows) or f"<tr><td colspan='{len(headers)}' class='sub'>暂无数据</td></tr>"
    return f"<table><thead><tr>{head}</tr></thead><tbody>{body}</tbody></table>"


def _tasks(items: list[dict]) -> str:
    return _table(["任务", "名称", "状态", "门禁", "通过率", "完成时间"], [[i["task_code"], i["task_name"], i["status"], i["gate_status"] or "无结论", _pct(i["pass_rate"]), i["completed_at"]] for i in items])


def _daily(items: list[dict]) -> str:
    return _table(["日期", "通过", "总数", "通过率"], [[i["date"], i["passed"], i["total"], _pct(i["pass_rate"])] for i in items])


def _online(online: dict) -> str:
    blocks = [_table(["指标", "通过", "失败", "错误", "通过率"], [[i["metric_name"], i["passed"], i["failed"], i["error"], _pct(i["pass_rate"])] for i in online.get("metrics") or []])]
    dims = online.get("dimensions") or []
    if dims:
        blocks.append(f"<h3 style='font-size:14px;margin:16px 0 8px'>按 {_e(online.get('dimension'))} 切片</h3>")
        blocks.append(_table(["取值", "通过", "失败", "结果数", "通过率"], [[i["value"], i["passed"], i["failed"], i["total"], _pct(i["pass_rate"])] for i in dims]))
    return "".join(blocks)


def _issues(issues: dict) -> str:
    return ("<div class='grid'><div><h3 style='font-size:14px'>按状态</h3>" + _table(["状态", "数量"], [[i["status"], i["count"]] for i in issues.get("by_status") or []]) + "</div><div><h3 style='font-size:14px'>按严重度</h3>" + _table(["严重度", "数量"], [[i["severity"], i["count"]] for i in issues.get("by_severity") or []]) + "</div></div>")


def render_dashboard_html(report: dict) -> str:
    online = report["online"]
    body = "".join([f"<section><h2>最近任务</h2>{_tasks(report['recent_tasks'])}</section>", f"<section><h2>任务通过率按天走势</h2>{_daily(report['task_daily'])}</section>", f"<section><h2>线上指标通过率</h2>{_online(online)}</section>", f"<section><h2>问题分布</h2>{_issues(report['issues'])}</section>"])
    return f"""<!DOCTYPE html>
<html lang="zh-CN"><head><meta charset="utf-8"><meta name="viewport" content="width=device-width,initial-scale=1">
<title>评测看板</title><style>{BASE_CSS}</style></head>
<body><div class="wrap"><header><h1>评测看板</h1>
<div class="sub">统计时间窗 {report['window']['days']} 天（任务走势 / 线上指标 / 问题分布） · 生成于 {_e(report['generated_at'])}</div>
<div class="badges"><span class="badge neutral">最近任务 {len(report['recent_tasks'])}</span>
<span class="badge neutral">线上通过率 {_pct(online.get('pass_rate'))}</span>
<span class="badge neutral">问题总数 {report['issues'].get('total', 0)}</span></div></header>
{body}
<footer>Marketing Agent Evaluation · 看板为服务端渲染的静态 HTML</footer>
</div></body></html>"""
