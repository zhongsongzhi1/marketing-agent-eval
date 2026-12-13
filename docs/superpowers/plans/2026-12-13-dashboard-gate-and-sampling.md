# 看板/报告中心 + 门禁阈值 + 分层抽样实施计划

> **For agentic workers:** REQUIRED SUB-SKILL: Use superpowers:subagent-driven-development (recommended) or superpowers:executing-plans to implement this plan task-by-task. Steps use checkbox (`- [ ]`) syntax for tracking.

**Goal:** 门禁阈值按任务配置、线上抽样按产品/渠道分层、新增服务端渲染的评测看板（HTML + JSON）。

**Architecture:** `task_service` 新增纯函数 `evaluate_gate`，`complete_task` 读 `config_snapshot["gate"]`；`online_eval_service` 用 `sample_pending_runs` 统一 recent/stratified 取样并由 API/调度/CLI 透传；新增 `dashboard_service` 聚合数据、`dashboard_html` 复用 `BASE_CSS` 渲染自包含页面，配 `/dashboard` 接口与 CLI。

**Tech Stack:** Python 3.11、FastAPI、SQLAlchemy 2.x async、asyncpg、PostgreSQL、pytest（asyncio_mode=auto、session 级 loop）。

## Global Constraints

- Windows PowerShell 5；统一 `.\.venv\Scripts\python.exe`，测试 `.\.venv\Scripts\python.exe -m pytest -q`。
- 不改数据库结构：`config_snapshot` 已是 JSONB，抽样与看板只用现有列，本计划无迁移。
- 服务 `app/services/*.py` 首参 `AsyncSession`，业务异常继承 `ValueError`；API 映射 404/409/422/400。
- CLI 退出码不变：`EXIT_PASSED=0`、`EXIT_ERROR=1`、`EXIT_BLOCKED=2`、`EXIT_REGRESSED=3`。
- 报告/看板自包含，共用 `app/reporting/styles.py` 的 `BASE_CSS`，动态内容一律 `html.escape`；不引入前端构建工具。
- 测试连远程 PostgreSQL，teardown 用原生 SQL 按前缀删，顺序：`eval_issue` → `agent_change_record`/`eval_result` → `agent_run`/`eval_case_run` → `eval_task` → `eval_case_version` → `eval_case`。
- 编码前缀固定：`GATE-THR-`、`ONLINE-SAMPLE-`、`DASH-`；测试复用各文件已有的 `client` fixture 与 `_cleanup()`。

## File Structure

**新建：** `app/services/dashboard_service.py`、`app/reporting/dashboard_html.py`、`app/api/dashboard.py`、`tests/test_dashboard.py`。
**修改：** `app/services/task_service.py`、`app/cli.py`、`app/services/online_eval_service.py`、`app/api/online.py`、`app/core/config.py`、`app/core/online_scheduler.py`、`app/main.py`、`tests/test_gate_cli.py`、`tests/test_online_eval.py`。

---

### Task 1: 门禁阈值（evaluate_gate + complete_task + CLI）

**Files:** Modify `app/services/task_service.py`（`GATE_BLOCKED` 之后、`create_task`、`complete_task:242-258`）、`app/cli.py:44-58`、`app/cli.py:154-166`；Test `tests/test_gate_cli.py`。

**Interfaces:**
- Consumes: `EvalTask.config_snapshot`（JSONB）、`eval_result`/`eval_case_run`、`InvalidTaskStateError`。
- Produces: `_normalize_gate_config(config: dict | None) -> dict`（`min_pass_rate`/`max_failed_cases`/`block_on`，非法抛 `InvalidTaskStateError`）；`evaluate_gate(passed_cases: int, failed_cases: int, total_cases: int, config: dict | None = None) -> str | None`（`config is None` 保持“任一用例含 FAIL 即 BLOCKED、无结论返回 None”）。
- Produces: CLI `run --min-pass-rate FLOAT --max-failed-cases INT`，写入 `config_snapshot["gate"]`。

- [ ] **Step 1: 写失败测试**

`tests/test_gate_cli.py` 补 `import pytest`，`from app.cli import EXIT_BLOCKED, EXIT_ERROR, EXIT_PASSED, async_main`，`from app.services.task_service import InvalidTaskStateError, evaluate_gate`，末尾追加：

```python
def test_evaluate_gate_unit():
    assert evaluate_gate(0, 0, 1, None) is None and evaluate_gate(1, 0, 1, None) == "PASSED"
    assert evaluate_gate(9, 1, 10, None) == "BLOCKED"
    assert evaluate_gate(19, 1, 20, {"min_pass_rate": 0.9, "max_failed_cases": 1}) == "PASSED"
    assert evaluate_gate(19, 1, 20, {"min_pass_rate": 0.95, "max_failed_cases": 1}) == "BLOCKED"
    assert evaluate_gate(19, 0, 20, {"block_on": ["FAIL", "ERROR"]}) == "BLOCKED"
    for bad in ({"min_pass_rate": 1.5}, {"max_failed_cases": -1}, {"block_on": []}):
        with pytest.raises(InvalidTaskStateError):
            evaluate_gate(1, 0, 1, bad)


async def test_gate_flags_relax_blocking(monkeypatch, capsys):
    code = "GATE-THR-001"
    await _make_dataset(code, {"marketing_compliance": {"enabled": True, "evaluator": "rule"}})
    monkeypatch.setattr("app.cli.get_agent_runner", lambda: StaticAgentRunner({"draft": "百分百下款 秒到账"}))
    try:
        exit_code = await async_main(["run", "--dataset-code", code, "--task-code", f"{code}-T1", "--min-pass-rate", "0", "--max-failed-cases", "1", "--json", "--timeout", "60"])
        summary = json.loads(capsys.readouterr().out.strip().splitlines()[-1])
        assert exit_code == EXIT_PASSED and summary["gate_status"] == "PASSED" and summary["failing_results"]
        async with AsyncSessionLocal() as session:
            config = await session.scalar(select(EvalTask.config_snapshot).where(EvalTask.id == summary["task_id"]))
        assert config["gate"] == {"min_pass_rate": 0.0, "max_failed_cases": 1}
    finally:
        await _cleanup(code)


async def test_gate_rejects_invalid_min_pass_rate(capsys):
    assert await async_main(["run", "--dataset-code", "GATE-THR-NONE", "--min-pass-rate", "1.5"]) == EXIT_ERROR
    assert "0,1" in capsys.readouterr().err
```

- [ ] **Step 2: 运行确认失败**

Run: `.\.venv\Scripts\python.exe -m pytest tests/test_gate_cli.py -q`
Expected: FAIL，`ImportError: cannot import name 'evaluate_gate'`。

- [ ] **Step 3: 最小实现**

`app/services/task_service.py` 在 `GATE_BLOCKED = "BLOCKED"` 之后插入：

```python
def _normalize_gate_config(config: dict | None) -> dict:
    """校验并补全门禁配置，非法配置直接拒绝，避免脏配置静默放行。"""
    if config is None:
        return {"min_pass_rate": None, "max_failed_cases": 0, "block_on": ["FAIL"]}
    rate = config.get("min_pass_rate")
    if rate is not None and (isinstance(rate, bool) or not isinstance(rate, (int, float)) or not 0 <= rate <= 1):
        raise InvalidTaskStateError(f"gate.min_pass_rate must be within [0,1], got {rate!r}")
    max_failed = config.get("max_failed_cases", 0)
    if isinstance(max_failed, bool) or not isinstance(max_failed, int) or max_failed < 0:
        raise InvalidTaskStateError(f"gate.max_failed_cases must be a non-negative int, got {max_failed!r}")
    block_on = config.get("block_on", ["FAIL"])
    if not isinstance(block_on, (list, tuple)) or not block_on or any(item not in ("FAIL", "ERROR") for item in block_on):
        raise InvalidTaskStateError(f"gate.block_on must be a non-empty subset of ['FAIL', 'ERROR'], got {block_on!r}")
    return {"min_pass_rate": float(rate) if rate is not None else None, "max_failed_cases": max_failed, "block_on": list(block_on)}


def evaluate_gate(passed_cases: int, failed_cases: int, total_cases: int, config: dict | None = None) -> str | None:
    """按门禁配置判定结论；config 为 None 时保持“任一失败即 BLOCKED”的旧语义。"""
    if total_cases <= 0:
        return None
    if config is None:
        return None if passed_cases == 0 and failed_cases == 0 else (GATE_BLOCKED if failed_cases > 0 else GATE_PASSED)
    gate = _normalize_gate_config(config)
    inconclusive = max(0, total_cases - passed_cases - failed_cases)
    if "FAIL" in gate["block_on"] and failed_cases > gate["max_failed_cases"]:
        return GATE_BLOCKED
    if "ERROR" in gate["block_on"] and inconclusive > 0:
        return GATE_BLOCKED
    if gate["min_pass_rate"] is not None and passed_cases / total_cases < gate["min_pass_rate"]:
        return GATE_BLOCKED
    return GATE_PASSED
```

`create_task` 在 `task = EvalTask(` 之前加 `_normalize_gate_config((config_snapshot or {}).get("gate"))`（API 侧提前拒绝脏配置，否则 `worker_pool` 吞异常会让任务卡在 RUNNING）。`complete_task` 删除 `has_failure` 那段 `select exists`，改为：

```python
    failed_eval_cases = await session.scalar(
        text(
            """
            select count(*) from (
                select r.case_run_id from eval_result r
                join eval_case_run cr on cr.id = r.case_run_id
                where cr.task_id = :task_id and r.status = 'FAIL'
                group by r.case_run_id
            ) t
            """
        ),
        {"task_id": task_id},
    )
    final_status = STATUS_FAILED if failed_cases else STATUS_SUCCESS
    gate_status = evaluate_gate(passed_cases or 0, failed_eval_cases or 0, total_cases, (task.config_snapshot or {}).get("gate") or None)
```

`app/cli.py`：

```python
    run.add_argument("--min-pass-rate", type=float, help="门禁最低通过率，如 0.95")
    run.add_argument("--max-failed-cases", type=int, help="门禁允许的失败用例数，缺省 0")
    # run_gate 首部（版本查询之前）：
    if args.min_pass_rate is not None and not 0 <= args.min_pass_rate <= 1:
        print("[gate] --min-pass-rate must be within [0,1]", file=sys.stderr); return EXIT_ERROR
    if args.max_failed_cases is not None and args.max_failed_cases < 0:
        print("[gate] --max-failed-cases must be >= 0", file=sys.stderr); return EXIT_ERROR
    # config 缺省分支之后：
    if args.min_pass_rate is not None or args.max_failed_cases is not None:
        gate = config.setdefault("gate", {})
        if args.min_pass_rate is not None:
            gate["min_pass_rate"] = args.min_pass_rate
        if args.max_failed_cases is not None:
            gate["max_failed_cases"] = args.max_failed_cases
```

- [ ] **Step 4: 运行测试**

Run: `.\.venv\Scripts\python.exe -m pytest tests/test_gate_cli.py tests/test_task_api.py -q`
Expected: 全通过（旧用例 `gate_status` 断言不变）。

- [ ] **Step 5: 提交**

```powershell
git add app/services/task_service.py app/cli.py tests/test_gate_cli.py
git commit -m "feat: make task gate thresholds configurable"
```

---

### Task 2: 线上分层抽样（service + API + 调度 + CLI）

**Files:** Modify `app/services/online_eval_service.py:241-273`、`app/api/online.py:44-50`、`app/api/online.py:180-224`、`app/core/config.py:47-52`、`app/core/online_scheduler.py:15-55`、`app/core/online_scheduler.py:97-110`、`app/cli.py:70-84`；Test `tests/test_online_eval.py`。

**Interfaces:**
- Consumes: `_dimension_expression`、`OnlineEvalError`、`DIMENSION_FIELDS`。
- Produces: `SAMPLE_STRATEGIES = ("recent", "stratified")`、`SAMPLE_SCAN_LIMIT = 1000`、`async sample_pending_runs(session, *, limit: int = 20, since: datetime | None = None, strategy: str = "recent", dimensions: tuple[str, ...] = ("product_code", "channel"), per_group: int = 5) -> list[AgentRun]`。
- Produces: `evaluate_pending_runs(..., strategy: str = "recent", per_group: int = 5)`；POST `/online/evaluate` 加 `strategy`（枚举）/`per_group`（>=1）；CLI `online --strategy`；`Settings.ONLINE_EVAL_SAMPLE_STRATEGY`/`ONLINE_EVAL_PER_GROUP`。

- [ ] **Step 1: 写失败测试**

`tests/test_online_eval.py` 补 `from app.services.online_eval_service import sample_pending_runs`，末尾追加（复用该文件的 `client` fixture 与 `_cleanup()`）：

```python
async def test_stratified_sampling_covers_every_product(client, capsys):
    codes = []
    for index, product in enumerate(["P-A", "P-A", "P-A", "P-B", "P-B", "P-C"]):
        run_code = f"ONLINE-SAMPLE-{uuid.uuid4().hex[:8]}-{index}"
        resp = await client.post("/online/runs", json={"run_code": run_code, "input_data": {"product_code": product, "channel": f"CH-{index}"}, "output_data": {"draft": "装修贷款年化 3.6%"}})
        assert resp.status_code == 201
        codes.append(run_code)

    async with AsyncSessionLocal() as session:
        runs = await sample_pending_runs(session, limit=3, strategy="stratified", dimensions=("product_code",), per_group=1)
        assert {run.input_data["product_code"] for run in runs} == {"P-A", "P-B", "P-C"}
        with pytest.raises(online_eval_service.OnlineEvalError):
            await sample_pending_runs(session, limit=3, strategy="stratified", per_group=0)

    resp = await client.post("/online/evaluate", json={"limit": 2, "include_llm": False, "strategy": "stratified", "per_group": 1})
    assert resp.status_code == 200 and len(resp.json()) == 2 and {item["run_code"] for item in resp.json()} <= set(codes)
    assert (await client.post("/online/evaluate", json={"limit": 2, "strategy": "random"})).status_code == 422
    assert (await client.get("/online/scheduler")).json()["sample_strategy"] in ("recent", "stratified")
    assert await async_main(["online", "--limit", "1", "--strategy", "stratified", "--no-llm", "--json"]) == EXIT_PASSED
    assert json.loads(capsys.readouterr().out.strip().splitlines()[-1])["evaluated"] >= 0
```

- [ ] **Step 2: 运行确认失败**

Run: `.\.venv\Scripts\python.exe -m pytest tests/test_online_eval.py -q`
Expected: FAIL，`ImportError: cannot import name 'sample_pending_runs'`。

- [ ] **Step 3: 最小实现**

`app/services/online_eval_service.py` 在 `DEFAULT_ONLINE_SPECS` 之后加常量，把 `list_pending_runs` 拆成“条件 + 取样”，新增 `sample_pending_runs`：

```python
SAMPLE_STRATEGIES = ("recent", "stratified")
# 分层抽样最多扫描的待评测运行数，避免一次拉全表
SAMPLE_SCAN_LIMIT = 1000


def _pending_conditions(since: datetime | None) -> list:
    evaluated = select(EvalResult.agent_run_id).where(EvalResult.agent_run_id.is_not(None)).scalar_subquery()
    conditions = [AgentRun.run_mode == RUN_MODE_PRODUCTION, AgentRun.status == "SUCCESS", AgentRun.id.not_in(evaluated)]
    if since is not None:
        conditions.append(AgentRun.created_at >= since)
    return conditions


async def list_pending_runs(session: AsyncSession, *, limit: int = 20, since: datetime | None = None) -> list[AgentRun]:
    result = await session.execute(select(AgentRun).where(*_pending_conditions(since)).order_by(AgentRun.id).limit(limit))
    return list(result.scalars().all())


async def sample_pending_runs(
    session: AsyncSession,
    *,
    limit: int = 20,
    since: datetime | None = None,
    strategy: str = "recent",
    dimensions: tuple[str, ...] = ("product_code", "channel"),
    per_group: int = 5,
) -> list[AgentRun]:
    """recent 按 id 顺序取前 limit 条；stratified 按维度分组后组间轮转，让每个产品/渠道都有样本。"""
    if limit < 1 or per_group < 1:
        raise OnlineEvalError(f"limit and per_group must be >= 1, got limit={limit} per_group={per_group}")
    if strategy not in SAMPLE_STRATEGIES:
        raise OnlineEvalError(f"unsupported strategy {strategy}, expected one of {SAMPLE_STRATEGIES}")
    if strategy == "recent":
        return await list_pending_runs(session, limit=limit, since=since)
    resolved = tuple(dict.fromkeys(dimensions))
    if not resolved:
        raise OnlineEvalError("dimensions must not be empty when strategy=stratified")
    expressions = [_dimension_expression(item).label(f"dim_{index}") for index, item in enumerate(resolved)]
    rows = (await session.execute(select(AgentRun, *expressions).where(*_pending_conditions(since)).order_by(AgentRun.id).limit(SAMPLE_SCAN_LIMIT))).all()
    buckets: dict[tuple, list[AgentRun]] = {}
    for row in rows:
        key = tuple("-" if value in (None, "") else str(value) for value in row[1:])
        bucket = buckets.setdefault(key, [])
        if len(bucket) < per_group:
            bucket.append(row[0])
    selected: list[AgentRun] = []
    while len(selected) < limit:
        progressed = False
        for key in buckets:
            if buckets[key] and len(selected) < limit:
                selected.append(buckets[key].pop(0)); progressed = True
        if not progressed:
            break
    return selected
```

同一次提交内的其余改动：

```python
# online_eval_service.evaluate_pending_runs 签名加 strategy: str = "recent", per_group: int = 5，取样行替换为
    runs = await sample_pending_runs(session, limit=limit, since=since, strategy=strategy, per_group=per_group)
# app/api/online.py -> BatchEvaluateRequest 加字段
    strategy: str = Field(default="recent", pattern="^(recent|stratified)$")
    per_group: int = Field(default=5, ge=1)
# app/api/online.py -> /online/scheduler 返回在 include_llm 之后加
        "sample_strategy": online_eval_scheduler.sample_strategy,
        "per_group": online_eval_scheduler.per_group,
# app/core/config.py -> ONLINE_EVAL_INCLUDE_LLM 之后加
    ONLINE_EVAL_SAMPLE_STRATEGY: str = "recent"
    ONLINE_EVAL_PER_GROUP: int = 5
# app/core/online_scheduler.py -> __init__ 加 sample_strategy/per_group 两个入参，随后落属性
        self.sample_strategy = sample_strategy if sample_strategy is not None else settings.ONLINE_EVAL_SAMPLE_STRATEGY
        self.per_group = per_group if per_group is not None else settings.ONLINE_EVAL_PER_GROUP
# run_once 取样改为
            runs = await online_eval_service.evaluate_pending_runs(session, limit=self.batch_limit, specs=specs, strategy=self.sample_strategy, per_group=self.per_group)
# app/cli.py -> online 子命令加参数，run_online 透传
    online.add_argument("--strategy", choices=["recent", "stratified"], default="recent", help="抽样策略")
            strategy=args.strategy,
```

- [ ] **Step 4: 运行测试**

Run: `.\.venv\Scripts\python.exe -m pytest tests/test_online_eval.py tests/test_online_scheduler.py -q`
Expected: 全通过。

- [ ] **Step 5: 提交**

```powershell
git add app/services/online_eval_service.py app/api/online.py app/core/config.py app/core/online_scheduler.py app/cli.py tests/test_online_eval.py
git commit -m "feat: add stratified sampling for online evaluation runs"
```

---

### Task 3: 看板（dashboard_service + dashboard_html + API + CLI）

**Files:** Create `app/services/dashboard_service.py`、`app/reporting/dashboard_html.py`、`app/api/dashboard.py`；Modify `app/main.py:14-66`、`app/cli.py:84-95`、`app/cli.py:464-482`；Test `tests/test_dashboard.py`。

**Interfaces:**
- Consumes: `online_eval_service.summarize_online`、`EvalTask`、`EvalIssue`、`AgentChangeRecord`、`BASE_CSS`。
- Produces: `async build_dashboard(session, *, days: int = 7) -> dict`，键 `generated_at`、`window{days,since}`、`recent_tasks[]`、`task_daily[]`、`online`、`issues{by_status[],by_severity[],total}`、`changes[]`。
- Produces: `render_dashboard_html(report: dict) -> str`；`GET /dashboard?days=7`、`GET /dashboard/summary?days=7`；CLI `dashboard --days 7 --out reports/dashboard.html`。

- [ ] **Step 1: 写失败测试**

```python
# tests/test_dashboard.py
import uuid
from datetime import datetime, timezone
from httpx import ASGITransport, AsyncClient
import pytest
from sqlalchemy import text
from app.cli import EXIT_PASSED, async_main
from app.core.database import AsyncSessionLocal
from app.main import app
from app.models import AgentChangeRecord, AgentRun, EvalIssue, EvalTask
from app.services import dashboard_service


@pytest.fixture
async def client():
    transport = ASGITransport(app=app)
    async with AsyncClient(transport=transport, base_url="http://test") as async_client:
        yield async_client
    async with AsyncSessionLocal() as session:
        tasks = "select id from eval_task where task_code like 'DASH-%'"
        runs = "select id from agent_run where run_code like 'DASH-%'"
        for sql in ("delete from eval_issue where issue_code like 'DASH-%'", "delete from agent_change_record where change_code like 'DASH-%'", f"delete from eval_result where agent_run_id in ({runs})", f"delete from agent_run where id in ({runs})", f"delete from eval_task where id in ({tasks})"):
            await session.execute(text(sql))
        await session.commit()


async def _seed() -> dict[str, str]:
    suffix = uuid.uuid4().hex[:8]
    async with AsyncSessionLocal() as session:
        task = EvalTask(task_code=f"DASH-TASK-{suffix}", task_name="<script>alert(1)</script>", evaluation_mode="REGRESSION", status="SUCCESS", total_cases=2, passed_cases=1, gate_status="BLOCKED", completed_at=datetime.now(timezone.utc))
        change = AgentChangeRecord(change_code=f"DASH-CHANGE-{suffix}", change_type="UPDATE", object_type="PROMPT", new_version="P3")
        run = AgentRun(run_code=f"DASH-RUN-{suffix}", run_mode="PRODUCTION", status="SUCCESS", input_data={"channel": "SMS"})
        session.add_all([task, change, run]); await session.flush()
        session.add(EvalIssue(issue_code=f"DASH-ISSUE-{suffix}", title="看板问题", business_issue_type="MARKETING_COMPLIANCE", severity="HIGH", status="PENDING", source_type="MANUAL", source_run_id=run.id))
        await session.commit()
        return {"task_code": task.task_code, "change_code": change.change_code}


async def test_dashboard_service_html_api_and_cli(client, tmp_path):
    seeded = await _seed()
    async with AsyncSessionLocal() as session:
        report = await dashboard_service.build_dashboard(session, days=7)
    mine = next(item for item in report["recent_tasks"] if item["task_code"] == seeded["task_code"])
    assert mine["pass_rate"] == 0.5 and mine["gate_status"] == "BLOCKED" and mine["completed_at"]
    assert report["online"]["dimension"] == "product_code" and report["issues"]["total"] >= 1
    assert any(item["change_code"] == seeded["change_code"] for item in report["changes"])
    page = await client.get("/dashboard", params={"days": 7})
    assert page.status_code == 200 and page.headers["content-type"].startswith("text/html")
    assert "评测看板" in page.text and "&lt;script&gt;" in page.text and "<script>alert(1)</script>" not in page.text
    assert (await client.get("/dashboard", params={"days": 0})).status_code == 422
    assert {"recent_tasks", "task_daily", "online", "issues", "changes"} <= set((await client.get("/dashboard/summary", params={"days": 7})).json())
    out_path = tmp_path / "dashboard.html"
    assert await async_main(["dashboard", "--days", "7", "--out", str(out_path)]) == EXIT_PASSED
    assert "评测看板" in out_path.read_text(encoding="utf-8")
```

- [ ] **Step 2: 运行确认失败**

Run: `.\.venv\Scripts\python.exe -m pytest tests/test_dashboard.py -q`
Expected: FAIL，`ModuleNotFoundError: No module named 'app.services.dashboard_service'`。

- [ ] **Step 3: 最小实现**

```python
# app/services/dashboard_service.py
"""看板数据装配：最近任务、任务通过率走势、线上指标、问题分布与变更记录。"""

from datetime import datetime, timedelta, timezone
from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession
from app.models import AgentChangeRecord, EvalIssue, EvalTask
from app.services import online_eval_service

RECENT_TASK_LIMIT = 10
RECENT_CHANGE_LIMIT = 5


def _rate(passed: int, total: int) -> float | None:
    return None if total <= 0 else round(passed / total, 4)


def _iso(value: datetime | None) -> str | None:
    return value.isoformat() if value is not None else None


async def build_dashboard(session: AsyncSession, *, days: int = 7) -> dict:
    """聚合看板数据；days 只影响任务走势与线上指标的时间窗。"""
    since = datetime.now(timezone.utc) - timedelta(days=days)
    tasks = (await session.execute(select(EvalTask).order_by(EvalTask.id.desc()).limit(RECENT_TASK_LIMIT))).scalars().all()
    daily = (await session.execute(select(func.date_trunc("day", EvalTask.completed_at).label("day"), func.sum(EvalTask.passed_cases), func.sum(EvalTask.total_cases)).where(EvalTask.completed_at.is_not(None), EvalTask.completed_at >= since).group_by("day").order_by("day"))).all()
    by_status = (await session.execute(select(EvalIssue.status, func.count()).group_by(EvalIssue.status).order_by(EvalIssue.status))).all()
    by_severity = (await session.execute(select(EvalIssue.severity, func.count()).group_by(EvalIssue.severity).order_by(EvalIssue.severity))).all()
    changes = (await session.execute(select(AgentChangeRecord).order_by(AgentChangeRecord.id.desc()).limit(RECENT_CHANGE_LIMIT))).scalars().all()
    return {
        "generated_at": datetime.now(timezone.utc).isoformat(),
        "window": {"days": days, "since": since.isoformat()},
        "recent_tasks": [{"task_id": i.id, "task_code": i.task_code, "task_name": i.task_name, "status": i.status, "gate_status": i.gate_status, "pass_rate": _rate(i.passed_cases, i.total_cases), "completed_at": _iso(i.completed_at)} for i in tasks],
        "task_daily": [{"date": day.date().isoformat(), "passed": int(passed or 0), "total": int(total or 0), "pass_rate": _rate(int(passed or 0), int(total or 0))} for day, passed, total in daily],
        "online": await online_eval_service.summarize_online(session, since=since, dimension="product_code"),
        "issues": {"by_status": [{"status": s, "count": int(c)} for s, c in by_status], "by_severity": [{"severity": s, "count": int(c)} for s, c in by_severity], "total": sum(int(c) for _, c in by_status)},
        "changes": [{"change_code": i.change_code, "change_type": i.change_type, "object_type": i.object_type, "new_version": i.new_version, "created_at": _iso(i.created_at)} for i in changes],
    }
```

```python
# app/reporting/dashboard_html.py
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
<div class="sub">时间窗 {report['window']['days']} 天 · 生成于 {_e(report['generated_at'])}</div>
<div class="badges"><span class="badge neutral">最近任务 {len(report['recent_tasks'])}</span>
<span class="badge neutral">线上通过率 {_pct(online.get('pass_rate'))}</span>
<span class="badge neutral">问题总数 {report['issues'].get('total', 0)}</span></div></header>
{body}
<footer>Marketing Agent Evaluation · 看板为服务端渲染的静态 HTML</footer>
</div></body></html>"""
```

```python
# app/api/dashboard.py
"""看板接口：服务端渲染 HTML 与 JSON 摘要。"""

from fastapi import APIRouter, Depends, Query
from fastapi.responses import HTMLResponse
from sqlalchemy.ext.asyncio import AsyncSession
from app.core.database import get_db
from app.reporting.dashboard_html import render_dashboard_html
from app.services import dashboard_service

router = APIRouter(prefix="/dashboard", tags=["Dashboard"])


@router.get("", response_class=HTMLResponse)
async def dashboard_page(days: int = Query(default=7, ge=1, le=90), db: AsyncSession = Depends(get_db)):
    """看板 HTML：最近任务、通过率走势、线上指标、问题分布。"""

    return HTMLResponse(content=render_dashboard_html(await dashboard_service.build_dashboard(db, days=days)))


@router.get("/summary")
async def dashboard_summary(days: int = Query(default=7, ge=1, le=90), db: AsyncSession = Depends(get_db)):
    """看板 JSON 摘要，供外部系统轮询。"""

    return await dashboard_service.build_dashboard(db, days=days)
```

`app/main.py` 加 `from app.api.dashboard import router as dashboard_router`，在 `app.include_router(report_router)` 之后加 `app.include_router(dashboard_router)`。`app/cli.py` 在 `return parser` 之前加子命令，`async_main` 之前加处理函数，分发中加 `if args.command == "dashboard": return await run_dashboard(args)`：

```python
    dashboard = sub.add_parser("dashboard", help="生成评测看板 HTML")
    dashboard.add_argument("--days", type=int, default=7, help="统计时间窗天数")
    dashboard.add_argument("--out", help="输出文件路径，默认 reports/dashboard.html")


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
```

- [ ] **Step 4: 运行测试**

Run: `.\.venv\Scripts\python.exe -m pytest tests/test_dashboard.py -q`
Run: `.\.venv\Scripts\python.exe -m pytest -q`
Expected: 前者 1 passed；全量无新增失败。

- [ ] **Step 5: 提交**

```powershell
git add app/services/dashboard_service.py app/reporting/dashboard_html.py app/api/dashboard.py app/main.py app/cli.py tests/test_dashboard.py
git commit -m "feat: add server-rendered dashboard service, HTML page, API and CLI"
```

---

## 跨计划依赖

- 变更回归与门禁计划：`config_snapshot["gate"]` 是本计划定义的门禁唯一入口，回归任务必须写入同一结构。
- 告警与线上质量计划：`/online/scheduler` 新增的 `sample_strategy`/`per_group` 字段与告警 payload 命名保持一致。
- 报告中心深化计划：`build_dashboard` 的返回结构是导出与订阅的数据契约，调整需同步 `render_dashboard_html` 与 `tests/test_dashboard.py`。
