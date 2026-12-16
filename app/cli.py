"""评测门禁命令行：一条命令跑完数据集并给出可直接进 CI 的结论。

用法：

    python -m app.cli run --dataset-code DS-001

退出码：0 通过；2 门禁 BLOCKED；1 执行失败或参数/环境错误。
"""

import argparse
import asyncio
import json
import sys
import time
from datetime import datetime, timedelta, timezone

from sqlalchemy import select

from app.agent.runner import get_agent_runner
from app.core.config import settings
from app.core.database import AsyncSessionLocal, engine
from app.core.worker_pool import execution_worker_pool
from app.models import (
    EvalCase,
    EvalCaseRun,
    EvalCaseVersion,
    EvalDataset,
    EvalDatasetVersion,
    EvalResult,
    EvalTask,
)
from app.services import execution_service, issue_service, task_service
from app.services.result_scope import exclude_replay_results

EXIT_PASSED = 0
EXIT_ERROR = 1
EXIT_BLOCKED = 2
EXIT_REGRESSED = 3


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(prog="app.cli", description="评测门禁命令行")
    sub = parser.add_subparsers(dest="command", required=True)

    run = sub.add_parser("run", help="对已发布的数据集版本跑一次门禁回归")
    run.add_argument("--dataset-code", required=True, help="数据集编码")
    run.add_argument("--version", help="数据集版本号，默认取最新已发布版本")
    run.add_argument("--task-code", help="任务编码，默认按时间生成")
    run.add_argument("--task-name", help="任务名称")
    run.add_argument("--evaluator-version", default="E1", help="评测器版本")
    run.add_argument(
        "--config-json",
        help='任务配置快照，如 \'{"channel": "WeChat", "variant_index": 0}\'',
    )
    run.add_argument("--workers", type=int, default=0, help="进程内 Worker 数，默认取配置")
    run.add_argument("--timeout", type=int, default=1800, help="整体超时（秒）")
    run.add_argument("--no-promote-issues", action="store_true", help="不自动把 FAIL 转成问题")
    run.add_argument("--json", action="store_true", help="只输出 JSON 结论")
    run.add_argument("--min-pass-rate", type=float, help="门禁最低通过率，如 0.95（[0,1]）")
    run.add_argument("--max-failed-cases", type=int, help="门禁允许的失败用例数（>=0），缺省 0")

    trend = sub.add_parser("trend", help="对比两个任务的评测趋势")
    trend.add_argument("--task-id", type=int, required=True, help="当前任务 id")
    trend.add_argument("--baseline-task-id", type=int, help="基线任务 id，默认自动选择")
    trend.add_argument("--fail-on-regression", action="store_true", help="出现新增失败时退出码 3")
    trend.add_argument("--json", action="store_true", help="只输出 JSON 结论")

    report = sub.add_parser("report", help="生成任务的 HTML 评测报告")
    report.add_argument("--task-id", type=int, required=True, help="任务 id")
    report.add_argument("--out", help="输出文件路径，默认 reports/task-<id>.html")
    report.add_argument("--no-trend", action="store_true", help="不包含趋势对比")

    online = sub.add_parser("online", help="抽样评测线上运行，输出线上质量基线")
    online.add_argument("--limit", type=int, default=20, help="本次最多评测的线上运行数")
    online.add_argument("--since", help="只处理该时间点之后的运行，ISO8601")
    online.add_argument("--until", help="只统计该时间点之前的运行，ISO8601")
    online.add_argument("--evaluator-version", default="ONLINE-E1", help="线上评测器版本")
    online.add_argument("--strategy", choices=["recent", "stratified"], default="recent", help="抽样策略")
    online.add_argument("--per-group", type=int, default=5, help="分层抽样时每个维度组合的最大条数")
    online.add_argument("--no-llm", action="store_true", help="只跑规则指标，不调用 LLM Judge")
    online.add_argument("--retry-errors", action="store_true", help="重跑上次 ERROR 的指标")
    online.add_argument("--promote-issues", action="store_true", help="把失败结果沉淀成问题")
    online.add_argument(
        "--dimension",
        help="按业务维度切片，如 product_code / channel / target_persona / scenario",
    )
    online.add_argument("--json", action="store_true", help="只输出 JSON 结论")

    online_report = sub.add_parser("online-report", help="生成线上质量 HTML 报告")
    online_report.add_argument("--since", help="统计起点，ISO8601，默认按 --days 回溯")
    online_report.add_argument("--until", help="统计终点，ISO8601")
    online_report.add_argument("--days", type=int, default=7, help="未指定 --since 时回溯的天数")
    online_report.add_argument("--limit", type=int, default=50, help="报告中最多列出的运行数")
    online_report.add_argument(
        "--dimension",
        help="报告中追加维度切片，如 product_code / channel / target_persona",
    )
    online_report.add_argument("--out", help="输出文件路径，默认 reports/online-report.html")

    replay = sub.add_parser("replay", help="按源运行重跑 Agent 并复评")
    replay.add_argument("--run-id", type=int, required=True, help="源 agent_run id")
    replay.add_argument("--json", action="store_true", help="只输出 JSON 结论")

    reproduce = sub.add_parser("reproduce", help="只重跑评测器核对历史结果")
    reproduce.add_argument("--run-id", type=int, required=True, help="agent_run id")
    reproduce.add_argument("--evaluator-version", help="只比对指定评测器版本的结果")
    reproduce.add_argument("--json", action="store_true", help="只输出 JSON 结论")

    diagnose = sub.add_parser("diagnose", help="自动分析问题根因")
    diagnose.add_argument("--issue-id", type=int, required=True)
    diagnose.add_argument("--no-llm", action="store_true", help="只跑规则归因")
    diagnose.add_argument("--json", action="store_true")

    case_from_issue = sub.add_parser("case-from-issue", help="从问题生成回归用例")
    case_from_issue.add_argument("--issue-id", type=int, required=True)
    case_from_issue.add_argument("--case-code")
    case_from_issue.add_argument("--json", action="store_true")

    import_cases = sub.add_parser("import-cases", help="从 JSON 文件批量导入用例")
    import_cases.add_argument("--file", required=True, help='JSON 数组或 {"cases": [...]}')
    import_cases.add_argument("--json", action="store_true", help="只输出 JSON 结论")

    approve = sub.add_parser("approve-case", help="审核单个用例版本")
    approve.add_argument("--case-version-id", type=int, required=True)
    approve.add_argument("--status", required=True, choices=["APPROVED", "REJECTED"])
    approve.add_argument("--approved-by", help="审核人，写入审核留痕")

    dashboard = sub.add_parser("dashboard", help="生成评测看板 HTML")
    dashboard.add_argument("--days", type=int, default=7, help="统计时间窗天数")
    dashboard.add_argument("--out", help="输出文件路径，默认 reports/dashboard.html")
    return parser


def _parse_datetime(value: str | None, flag: str) -> datetime | None:
    if not value:
        return None
    try:
        parsed = datetime.fromisoformat(value.replace("Z", "+00:00"))
    except ValueError as exc:
        raise ValueError(f"{flag} 不是合法的 ISO8601 时间：{value}") from exc
    if parsed.tzinfo is None:
        parsed = parsed.replace(tzinfo=timezone.utc)
    return parsed


async def _latest_published_version(
    dataset_code: str, version: str | None
) -> tuple[EvalDatasetVersion | None, str | None]:
    async with AsyncSessionLocal() as session:
        dataset = await session.scalar(
            select(EvalDataset).where(EvalDataset.dataset_code == dataset_code)
        )
        if dataset is None:
            return None, f"dataset {dataset_code} not found"

        stmt = select(EvalDatasetVersion).where(
            EvalDatasetVersion.dataset_id == dataset.id,
            EvalDatasetVersion.status == "PUBLISHED",
        )
        if version:
            stmt = stmt.where(EvalDatasetVersion.version == version)
        stmt = stmt.order_by(EvalDatasetVersion.version.desc()).limit(1)
        found = await session.scalar(stmt)
        if found is None:
            return None, f"dataset {dataset_code} has no published version to run"
        return found, None


async def _failing_cases(task_id: int) -> list[dict]:
    async with AsyncSessionLocal() as session:
        rows = (
            await session.execute(
                select(EvalResult.metric_name, EvalResult.score, EvalCase.case_code)
                .join(EvalCaseRun, EvalCaseRun.id == EvalResult.case_run_id)
                .join(EvalCaseVersion, EvalCaseVersion.id == EvalCaseRun.case_version_id)
                .join(EvalCase, EvalCase.id == EvalCaseVersion.case_id)
                .where(
                    EvalCaseRun.task_id == task_id,
                    EvalResult.status == "FAIL",
                    exclude_replay_results(),
                )
                .order_by(EvalResult.id)
            )
        ).all()
    return [
        {
            "case_code": row.case_code,
            "metric": row.metric_name,
            "score": str(row.score) if row.score is not None else None,
        }
        for row in rows
    ]


async def run_gate(args) -> int:
    if args.min_pass_rate is not None and not 0 <= args.min_pass_rate <= 1:
        print("[gate] --min-pass-rate must be within [0,1]", file=sys.stderr)
        return EXIT_ERROR
    if args.max_failed_cases is not None and args.max_failed_cases < 0:
        print("[gate] --max-failed-cases must be >= 0", file=sys.stderr)
        return EXIT_ERROR

    version, error = await _latest_published_version(args.dataset_code, args.version)
    if version is None:
        print(f"[gate] {error}", file=sys.stderr)
        return EXIT_ERROR

    config = json.loads(args.config_json) if args.config_json else {}
    if not config:
        config = {"agent": {"version": "CLI"}, "channel": "WeChat"}

    if args.min_pass_rate is not None or args.max_failed_cases is not None:
        gate = config.setdefault("gate", {})
        if args.min_pass_rate is not None:
            gate["min_pass_rate"] = args.min_pass_rate
        if args.max_failed_cases is not None:
            gate["max_failed_cases"] = args.max_failed_cases

    task_code = args.task_code or f"GATE-{datetime.now(timezone.utc):%Y%m%d%H%M%S}"
    async with AsyncSessionLocal() as session:
        task = await task_service.create_task(
            session,
            task_code=task_code,
            task_name=args.task_name or f"门禁回归 {version.version}",
            evaluation_mode="REGRESSION",
            dataset_version_ids=[version.id],
            config_snapshot=config,
            evaluator_version=args.evaluator_version,
        )
        await task_service.start_task(session, task.id)
        await session.commit()
        task_id = task.id
        dispatched, skipped = await execution_service.count_pending_runs(
            session, task_id=task_id
        )
        await session.commit()

    if dispatched == 0:
        print(f"[gate] task {task_code} has no runnable case", file=sys.stderr)
        return EXIT_ERROR

    execution_worker_pool.register_runner(task_id, get_agent_runner())
    await execution_worker_pool.start(args.workers or settings.QUEUE_INPROCESS_WORKERS or 2)

    deadline = time.monotonic() + args.timeout
    while True:
        async with AsyncSessionLocal() as poll:
            current = await poll.get(EvalTask, task_id)
            status = current.status
            gate_status = current.gate_status
        if status != "RUNNING":
            break
        if time.monotonic() > deadline:
            print(f"[gate] task {task_code} timed out after {args.timeout}s", file=sys.stderr)
            return EXIT_ERROR
        await asyncio.sleep(1)

    created_issues: list[dict] = []
    if not args.no_promote_issues:
        async with AsyncSessionLocal() as session:
            issues, already = await issue_service.promote_failed_results(session, task_id)
            await session.commit()
            created_issues = [
                {"issue_code": issue.issue_code, "severity": issue.severity}
                for issue in issues
            ]
    else:
        already = 0

    async with AsyncSessionLocal() as session:
        final = await session.get(EvalTask, task_id)
        summary = {
            "task_code": task_code,
            "task_id": task_id,
            "dataset_code": args.dataset_code,
            "dataset_version": version.version,
            "status": final.status,
            "gate_status": final.gate_status,
            "total_cases": final.total_cases,
            "success_cases": final.success_cases,
            "failed_cases": final.failed_cases,
            "passed_cases": final.passed_cases,
            "dispatched_cases": dispatched,
            "skipped_cases": skipped,
            "issues_created": len(created_issues),
            "issues_existing": already,
            "issues": created_issues,
        }

    failing = await _failing_cases(task_id)
    summary["failing_results"] = failing

    if args.json:
        print(json.dumps(summary, ensure_ascii=False))
    else:
        print(
            f"[gate] {task_code} dataset={args.dataset_code}@{version.version} "
            f"status={final.status} gate={final.gate_status or '-'} "
            f"cases={final.total_cases} passed={final.passed_cases} "
            f"failed={final.failed_cases}"
        )
        for item in failing:
            print(f"  FAIL {item['case_code']} :: {item['metric']} ({item['score']})")
        print(
            f"[gate] issues created={len(created_issues)} existing={already}"
        )

    if final.status != "SUCCESS":
        return EXIT_ERROR
    if final.gate_status == "BLOCKED":
        return EXIT_BLOCKED
    return EXIT_PASSED


async def run_trend(args) -> int:
    from app.services import trend_service

    async with AsyncSessionLocal() as session:
        try:
            report = await trend_service.compare_tasks(
                session, args.task_id, args.baseline_task_id
            )
        except trend_service.TrendNotFoundError as exc:
            print(f"[trend] {exc}", file=sys.stderr)
            return EXIT_ERROR
        except trend_service.TrendStateError as exc:
            print(f"[trend] {exc}", file=sys.stderr)
            return EXIT_ERROR

    if args.json:
        print(json.dumps(report, ensure_ascii=False, default=str))
    else:
        current = report["current"]
        baseline = report["baseline"]
        print(
            f"[trend] {current['task_code']} passed={current['passed_cases']}"
            f"/{current['total_cases']} gate={current['gate_status'] or '-'}"
        )
        if baseline is None:
            print(f"[trend] {report['message']}")
        else:
            print(
                f"[trend] baseline={baseline['task_code']} "
                f"passed={baseline['passed_cases']}/{baseline['total_cases']} "
                f"gate={baseline['gate_status'] or '-'}"
            )
        for metric in report["metrics"]:
            print(
                f"  {metric['metric_name']}: "
                f"{metric['baseline_pass_rate']} -> {metric['current_pass_rate']} "
                f"(delta {metric['delta']})"
            )
        for item in report["new_failures"]:
            print(f"  NEW-FAIL {item['case_code']} :: {', '.join(item['failures'])}")
        for item in report["fixed"]:
            print(f"  FIXED    {item['case_code']}")
        for item in report["still_failing"]:
            print(f"  STILL    {item['case_code']} :: {', '.join(item['failures'])}")
        print(f"[trend] verdict={report['verdict']}")

    if args.fail_on_regression and report["verdict"] == trend_service.VERDICT_REGRESSED:
        return EXIT_REGRESSED
    return EXIT_PASSED


async def run_report(args) -> int:
    from pathlib import Path

    from app.reporting.html import render_report_html
    from app.services import report_service

    async with AsyncSessionLocal() as session:
        try:
            report = await report_service.build_task_report(
                session, args.task_id, include_trend=not args.no_trend
            )
        except report_service.ReportNotFoundError as exc:
            print(f"[report] {exc}", file=sys.stderr)
            return EXIT_ERROR

    out_path = Path(args.out or f"reports/task-{args.task_id}.html")
    out_path.parent.mkdir(parents=True, exist_ok=True)
    out_path.write_text(render_report_html(report), encoding="utf-8")
    print(f"[report] {out_path.resolve()}")
    return EXIT_PASSED


async def run_online(args) -> int:
    from app.services import online_eval_service

    try:
        since = _parse_datetime(args.since, "--since")
        until = _parse_datetime(args.until, "--until")
    except ValueError as exc:
        print(f"[online] {exc}", file=sys.stderr)
        return EXIT_ERROR

    specs = online_eval_service.rule_only_specs() if args.no_llm else None
    async with AsyncSessionLocal() as session:
        try:
            runs = await online_eval_service.evaluate_pending_runs(
                session,
                limit=args.limit,
                since=since,
                specs=specs,
                evaluator_version=args.evaluator_version,
                retry_errors=args.retry_errors,
                strategy=args.strategy,
                per_group=args.per_group,
            )
        except online_eval_service.OnlineEvalError as exc:
            print(f"[online] {exc}", file=sys.stderr)
            return EXIT_ERROR
        try:
            summary = await online_eval_service.summarize_online(
                session, since=since, until=until, dimension=args.dimension
            )
        except online_eval_service.OnlineEvalError as exc:
            print(f"[online] {exc}", file=sys.stderr)
            return EXIT_ERROR

        created: list[dict] = []
        already = 0
        if args.promote_issues:
            issues, already = await online_eval_service.promote_online_failures(
                session, since=since, until=until
            )
            await session.commit()
            created = [
                {"issue_code": issue.issue_code, "severity": issue.severity}
                for issue in issues
            ]

    evaluated = sum(1 for item in runs if item["status"] == "EVALUATED")
    skipped_runs = len(runs) - evaluated

    if args.json:
        print(
            json.dumps(
                {
                    "evaluated": evaluated,
                    "skipped_runs": skipped_runs,
                    "runs": runs,
                    "summary": summary,
                    "issues_created": len(created),
                    "issues_existing": already,
                    "issues": created,
                },
                ensure_ascii=False,
                default=str,
            )
        )
        return EXIT_PASSED

    print(
        f"[online] evaluated={evaluated} skipped={skipped_runs} "
        f"results={summary['results_total']}"
    )
    for metric in summary["metrics"]:
        rate = metric["pass_rate"]
        print(
            f"  {metric['metric_name']}: {metric['passed']}/{metric['total']} "
            f"pass_rate={rate if rate is not None else '-'}"
        )
    for item in summary["dimensions"]:
        print(
            f"  [{summary['dimension']}] {item['value']}: "
            f"{item['passed']}/{item['total']} "
            f"pass_rate={item['pass_rate'] if item['pass_rate'] is not None else '-'}"
        )
    for item in runs:
        if item["status"] != "EVALUATED":
            print(f"  SKIP {item['run_code']} :: {item['reason']}")
            continue
        for result in item["results"]:
            if result["status"] != "PASS":
                print(
                    f"  FAIL {item['run_code']} :: {result['metric_name']} "
                    f"({result['score']})"
                )
    print(
        f"[online] runs_evaluated={summary['runs_evaluated']} "
        f"pass_rate={summary['pass_rate']}"
    )
    if args.promote_issues:
        print(f"[online] issues created={len(created)} existing={already}")
    return EXIT_PASSED


async def run_online_report(args) -> int:
    from pathlib import Path

    from app.reporting.online_html import render_online_report_html
    from app.services import online_eval_service, report_service

    try:
        since = _parse_datetime(args.since, "--since")
        until = _parse_datetime(args.until, "--until")
    except ValueError as exc:
        print(f"[online-report] {exc}", file=sys.stderr)
        return EXIT_ERROR
    if since is None:
        since = datetime.now(timezone.utc) - timedelta(days=args.days)

    async with AsyncSessionLocal() as session:
        try:
            report = await report_service.build_online_report(
                session,
                since=since,
                until=until,
                run_limit=args.limit,
                dimension=args.dimension,
            )
        except online_eval_service.OnlineEvalError as exc:
            print(f"[online-report] {exc}", file=sys.stderr)
            return EXIT_ERROR

    out_path = Path(args.out or "reports/online-report.html")
    out_path.parent.mkdir(parents=True, exist_ok=True)
    out_path.write_text(render_online_report_html(report), encoding="utf-8")
    print(f"[online-report] {out_path.resolve()}")
    return EXIT_PASSED


async def run_replay(args) -> int:
    from app.services import replay_service

    async with AsyncSessionLocal() as session:
        try:
            agent_run, results = await replay_service.replay_agent_run(session, args.run_id, get_agent_runner())
        except replay_service.ReplayError as exc:
            print(f"[replay] {exc}", file=sys.stderr)
            return EXIT_ERROR
        await session.commit()
        payload = {
            "source_run_id": args.run_id,
            "agent_run_id": agent_run.id,
            "run_code": agent_run.run_code,
            "status": agent_run.status,
            "ledger_hash": agent_run.ledger_hash,
            "results": [
                {"metric_name": item.metric_name, "status": item.status, "score": str(item.score) if item.score is not None else None}
                for item in results
            ],
        }
    if args.json:
        print(json.dumps(payload, ensure_ascii=False))
    else:
        print(f"[replay] run={payload['run_code']} status={payload['status']} ledger={payload['ledger_hash']}")
        for item in payload["results"]:
            print(f"  {item['metric_name']}: {item['status']} ({item['score']})")
    return EXIT_PASSED if payload["status"] == "SUCCESS" else EXIT_ERROR


async def run_reproduce(args) -> int:
    from app.services import replay_service

    async with AsyncSessionLocal() as session:
        try:
            report = await replay_service.reproduce_results(session, args.run_id, evaluator_version=args.evaluator_version)
        except replay_service.ReplayError as exc:
            print(f"[reproduce] {exc}", file=sys.stderr)
            return EXIT_ERROR
    if args.json:
        print(json.dumps(report, ensure_ascii=False))
    else:
        print(f"[reproduce] run={report['agent_run_id']} consistent={report['consistent']}")
        for item in report["items"]:
            print(f"  {item['metric_name']}: stored={item['stored_status']} reproduced={item['reproduced_status']} same={item['same']}")
    return EXIT_PASSED if report["consistent"] else EXIT_ERROR


async def run_diagnose(args) -> int:
    from app.services import diagnosis_service

    async with AsyncSessionLocal() as session:
        try:
            report = await diagnosis_service.diagnose_issue(
                session, args.issue_id, use_llm=not args.no_llm
            )
            await session.commit()
        except (issue_service.IssueServiceError, diagnosis_service.DiagnosisError) as exc:
            print(f"[diagnose] {exc}", file=sys.stderr)
            return EXIT_ERROR
    if args.json:
        print(json.dumps(report, ensure_ascii=False, default=str))
    else:
        print(
            f"[diagnose] issue={report['issue_id']} method={report['analysis_method']} "
            f"confirmed={report['confirmed_cause'] or '-'}"
        )
        for item in report["candidates"]:
            print(f"  {item['cause']}: {item['confidence']} ({item['source']})")
    return EXIT_PASSED


async def run_case_from_issue(args) -> int:
    from sqlalchemy.exc import IntegrityError

    from app.services import case_service, diagnosis_service

    async with AsyncSessionLocal() as session:
        try:
            case, version = await diagnosis_service.create_regression_case_from_issue(
                session, args.issue_id, case_code=args.case_code
            )
            tags = [item.tag for item in await case_service.list_tags(session, case.id)]
            await session.commit()
        except (issue_service.IssueServiceError, diagnosis_service.DiagnosisError) as exc:
            print(f"[case-from-issue] {exc}", file=sys.stderr)
            return EXIT_ERROR
        except IntegrityError:
            print("[case-from-issue] case_code already exists", file=sys.stderr)
            return EXIT_ERROR
        payload = {
            "issue_id": args.issue_id,
            "case_id": case.id,
            "case_code": case.case_code,
            "case_name": case.case_name,
            "case_version_id": version.id,
            "version": version.version,
            "tags": tags,
        }
    if args.json:
        print(json.dumps(payload, ensure_ascii=False))
    else:
        print(
            f"[case-from-issue] case={payload['case_code']} "
            f"version={payload['version']} tags={','.join(tags)}"
        )
    return EXIT_PASSED


async def run_import_cases(args) -> int:
    from pathlib import Path

    from app.services import case_import_service

    try:
        raw = json.loads(Path(args.file).read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError) as exc:
        print(f"[import-cases] cannot read {args.file}: {exc}", file=sys.stderr)
        return EXIT_ERROR
    payloads = raw.get("cases") if isinstance(raw, dict) else raw
    if not isinstance(payloads, list):
        print('[import-cases] JSON must be a list or {"cases": [...]}', file=sys.stderr)
        return EXIT_ERROR
    if len(payloads) > 200:
        print(f"[import-cases] too many cases: {len(payloads)}, max 200 per batch", file=sys.stderr)
        return EXIT_ERROR
    async with AsyncSessionLocal() as session:
        result = await case_import_service.import_cases(session, payloads, created_by="cli")
        await session.commit()
    if args.json:
        print(json.dumps(result, ensure_ascii=False))
    else:
        print(f"[import-cases] created={len(result['created'])} skipped={len(result['skipped'])} "
              f"failed={len(result['failed'])}")
        for item in result["failed"]:
            print(f"  FAILED {item['case_code']} :: {item['error']}")
    if result["failed"] and not result["created"]:
        return EXIT_ERROR
    return EXIT_PASSED


async def run_dashboard(args) -> int:
    from pathlib import Path
    from app.reporting.dashboard_html import render_dashboard_html
    from app.services import dashboard_service

    async with AsyncSessionLocal() as session:
        report = await dashboard_service.build_dashboard(session, days=args.days)
    out_path = Path(args.out or "reports/dashboard.html")
    out_path.parent.mkdir(parents=True, exist_ok=True)
    out_path.write_text(render_dashboard_html(report), encoding="utf-8")
    print(f"[dashboard] {out_path.resolve()}")
    return EXIT_PASSED


async def run_approve_case(args) -> int:
    from app.services import case_service

    async with AsyncSessionLocal() as session:
        try:
            version = await case_service.set_approval_status(
                session, args.case_version_id, args.status,
                approved_by=args.approved_by,
            )
            await session.commit()
        except (case_service.CaseNotFoundError, case_service.ApprovalTransitionError) as exc:
            await session.rollback()
            print(f"[approve-case] {exc}", file=sys.stderr)
            return EXIT_ERROR
    print(f"[approve-case] case_version={version.id} status={version.approval_status}")
    return EXIT_PASSED


async def async_main(argv: list[str] | None = None) -> int:
    args = build_parser().parse_args(argv)
    try:
        if args.command == "run":
            return await run_gate(args)
        if args.command == "trend":
            return await run_trend(args)
        if args.command == "report":
            return await run_report(args)
        if args.command == "online":
            return await run_online(args)
        if args.command == "online-report":
            return await run_online_report(args)
        if args.command == "replay":
            return await run_replay(args)
        if args.command == "reproduce":
            return await run_reproduce(args)
        if args.command == "diagnose":
            return await run_diagnose(args)
        if args.command == "case-from-issue":
            return await run_case_from_issue(args)
        if args.command == "import-cases":
            return await run_import_cases(args)
        if args.command == "approve-case":
            return await run_approve_case(args)
        if args.command == "dashboard":
            return await run_dashboard(args)
        return EXIT_ERROR
    finally:
        await execution_worker_pool.stop()
        await engine.dispose()


def main() -> None:
    raise SystemExit(asyncio.run(async_main(sys.argv[1:])))


if __name__ == "__main__":
    main()
