# Transcript Ledger 与历史回放/结果复现实施计划

> **For agentic workers:** REQUIRED SUB-SKILL: Use superpowers:subagent-driven-development (recommended) or superpowers:executing-plans to implement this plan task-by-task. Steps use checkbox (`- [ ]`) syntax for tracking.

**Goal:** 为每次 Agent 运行建立事件账本，并支持按历史运行重跑 Agent（回放）与只重跑评测器（结果复现）。

**Architecture:** 新增 `agent_event` 表保存事件与链式哈希，`agent_run` 增加账本哈希与历史依赖快照列；`transcript_service` 统一追加/读取事件并计算 `ledger_hash`；执行链路与线上接入写账本；`replay_service` 生成 `REPLAY` 运行并复评，或只读比对已存结果；API 挂 `/runs` 前缀，CLI 增加 `replay` / `reproduce`。

**Tech Stack:** Python 3.11、FastAPI、SQLAlchemy 2.x async、asyncpg、Alembic、PostgreSQL、pytest（asyncio_mode=auto、session 级 event loop）。

## Global Constraints

- Windows PowerShell 5，命令统一用 `.\.venv\Scripts\python.exe`。
- 测试：`.\.venv\Scripts\python.exe -m pytest -q`；单文件：`.\.venv\Scripts\python.exe -m pytest tests/test_xxx.py -q`。
- 迁移：`.\.venv\Scripts\python.exe -m alembic revision --autogenerate -m "..."`、`.\.venv\Scripts\python.exe -m alembic upgrade head`；当前最新迁移 `5c9a1f7b2d40`。
- 模型在 `app/models/*.py`（`Base` 来自 `app/core/database.py`），服务第一个参数为 `AsyncSession`，业务异常继承 `ValueError`。
- API 用 `APIRouter(prefix=..., tags=[...])`，异常映射 `HTTPException`（404 不存在 / 409 状态冲突 / 400 参数错误）。
- CLI 退出码：`EXIT_PASSED = 0`、`EXIT_ERROR = 1`、`EXIT_BLOCKED = 2`、`EXIT_REGRESSED = 3`。
- 测试连远程 PostgreSQL，必须自清理；编码前缀：`ONLINE-REPLAY-`、`REPLAY-TEST-`、`REPLAY-TEST-TASK-`、`REPLAY-TEST-CASE-`。
- 测试用 `httpx.ASGITransport + AsyncClient`；teardown 用原生 SQL 按前缀删 `agent_event` → `eval_result` → `agent_run` → `eval_case_run` → `eval_task` → `eval_case`。
- LLM 统一 `monkeypatch.setattr(llm_judge, "get_llm_judge", lambda: FakeJudge(...))` 注入。
- `reproduce_results` 只读：不得新增、修改、删除任何 `EvalResult`。

## File Structure

**新建：**
- `alembic/versions/8e4c1a9d2b57_add_agent_event_and_run_ledger_snapshot.py`：建 `agent_event` 表、给 `agent_run` 加快照与哈希列。
- `app/services/transcript_service.py`：事件追加、读取、规范化哈希、账本哈希计算与回写。
- `app/services/replay_service.py`：`replay_agent_run` 历史回放、`reproduce_results` 结果复现。
- `app/api/replays.py`：`/runs/{id}/replay|events|transcript|reproduce` 接口。
- `tests/test_transcript_ledger.py`：账本模型、迁移、服务与执行/线上接入测试。
- `tests/test_replay_service.py`：回放与复现服务测试。
- `tests/test_replay_api.py`：回放/事件/复现 API 与 CLI 测试。

**修改：**
- `app/models/run.py`：新增 `AgentEvent` 模型与 `AgentRun` 的 `ledger_hash`、`prompt_hash`、`prompt_content`、`rag_context`、`tool_responses`。
- `app/models/__init__.py`：导出 `AgentEvent`。
- `app/services/execution_service.py`：执行前后写 INPUT/OUTPUT/ERROR 并 finalize。
- `app/services/online_eval_service.py`：`ingest_agent_run` 支持 `events` 参数并写账本。
- `app/main.py`：注册 `replays` router。
- `app/cli.py`：新增 `replay`、`reproduce` 子命令与处理函数。

---

### Task 1: 账本模型、迁移、服务与执行链路接入

**Files:**
- Modify: `app/models/run.py`、`app/models/__init__.py`
- Create: `alembic/versions/8e4c1a9d2b57_add_agent_event_and_run_ledger_snapshot.py`、`app/services/transcript_service.py`
- Modify: `app/services/execution_service.py`、`app/services/online_eval_service.py`
- Test: `tests/test_transcript_ledger.py`

**Interfaces:**
- Consumes: `Base`、`AgentRunner.run`、`evaluate_specs`。
- Produces: `AgentEvent(id, agent_run_id, sequence, event_type, node_name, tool_name, payload, payload_hash, occurred_at, created_at)`；`AgentRun.ledger_hash/prompt_hash/prompt_content/rag_context/tool_responses`。
- Produces: `canonical_payload_hash(payload: dict) -> str`、`compute_ledger_hash(events: list[AgentEvent]) -> str`、`async append_event(session, agent_run_id: int, event_type: str, payload: dict, *, node_name=None, tool_name=None, occurred_at=None) -> AgentEvent`、`async list_events(session, agent_run_id: int) -> list[AgentEvent]`、`async finalize_ledger(session, agent_run_id: int) -> str`。
- Produces: `TranscriptError(ValueError)`、`AgentRunNotFoundError(TranscriptError)`；`ingest_agent_run(..., events: list[dict] | None = None)`。

- [ ] **Step 1: 写失败测试**

```python
# tests/test_transcript_ledger.py
import uuid

import pytest
from sqlalchemy import text

from app.agent.runner import StaticAgentRunner
from app.core.database import AsyncSessionLocal
from app.models import EvalCase, EvalCaseRun, EvalCaseVersion, EvalTask
from app.services import execution_service, online_eval_service, transcript_service


async def _cleanup() -> None:
    async with AsyncSessionLocal() as session:
        tasks = "select id from eval_task where task_code like 'REPLAY-TEST-TASK-%'"
        case_runs = f"select id from eval_case_run where task_id in ({tasks})"
        runs = f"select id from agent_run where case_run_id in ({case_runs}) or run_code like 'ONLINE-REPLAY-%'"
        await session.execute(text(f"delete from agent_event where agent_run_id in ({runs})"))
        await session.execute(text(f"delete from eval_result where agent_run_id in ({runs}) or case_run_id in ({case_runs})"))
        await session.execute(text(f"delete from agent_run where id in ({runs})"))
        await session.execute(text(f"delete from eval_case_run where task_id in ({tasks})"))
        await session.execute(text(f"delete from eval_task where id in ({tasks})"))
        await session.execute(text("delete from eval_case where case_code like 'REPLAY-TEST-CASE-%'"))
        await session.commit()


async def _started_case_run() -> tuple[int, int]:
    async with AsyncSessionLocal() as session:
        task = EvalTask(task_code=f"REPLAY-TEST-TASK-{uuid.uuid4().hex[:8]}", task_name="账本任务", evaluation_mode="OFFLINE", status="RUNNING")
        case = EvalCase(case_code=f"REPLAY-TEST-CASE-{uuid.uuid4().hex[:8]}", case_name="账本用例", category="CONTENT_QUALITY")
        session.add_all([task, case])
        await session.flush()
        version = EvalCaseVersion(case_id=case.id, version=1, input_data={"channel": "SMS"}, evaluation_specs={"marketing_compliance": {"enabled": True, "evaluator": "rule"}})
        session.add(version)
        await session.flush()
        case_run = EvalCaseRun(task_id=task.id, case_version_id=version.id, run_status="PENDING", input_data={"channel": "SMS"})
        session.add(case_run)
        await session.commit()
        return task.id, case_run.id


async def test_ledger_schema_and_service() -> None:
    try:
        async with AsyncSessionLocal() as session:
            run_id = (await session.execute(text("insert into agent_run (run_code, run_mode, status) values (:c, 'EVALUATION', 'SUCCESS') returning id"), {"c": f"REPLAY-TEST-{uuid.uuid4().hex[:8]}"})).scalar_one()
            await session.execute(text("update agent_run set prompt_hash=:h, prompt_content='p', rag_context='{}'::jsonb, tool_responses='{}'::jsonb where id=:i"), {"h": "1" * 64, "i": run_id})
            await session.commit()
        async with AsyncSessionLocal() as session:
            first = await transcript_service.append_event(session, run_id, "INPUT", {"input_data": {"channel": "SMS"}})
            second = await transcript_service.append_event(session, run_id, "TOOL_CALL", {"name": "product_api"}, tool_name="product_api")
            await session.commit()
        assert (first.sequence, second.sequence) == (1, 2)
        assert first.payload_hash == transcript_service.canonical_payload_hash({"input_data": {"channel": "SMS"}})
        async with AsyncSessionLocal() as session:
            events = await transcript_service.list_events(session, run_id)
            ledger = await transcript_service.finalize_ledger(session, run_id)
            await session.commit()
            assert [event.sequence for event in events] == [1, 2]
            assert ledger == transcript_service.compute_ledger_hash(events)
            assert await session.scalar(text("select ledger_hash from agent_run where id=:i"), {"i": run_id}) == ledger
            with pytest.raises(transcript_service.AgentRunNotFoundError):
                await transcript_service.list_events(session, 99999999)
            with pytest.raises(transcript_service.TranscriptError):
                await transcript_service.append_event(session, run_id, "UNKNOWN", {})
    finally:
        await _cleanup()


async def test_execution_and_online_ingest_write_ledger() -> None:
    task_id, case_run_id = await _started_case_run()
    try:
        async with AsyncSessionLocal() as session:
            case_run, agent_run, results = await execution_service.execute_case_run(session, task_id=task_id, case_run_id=case_run_id, runner=StaticAgentRunner({"draft": "装修贷款年化 3.6%"}))
            await session.commit()
            assert results and case_run.run_status == "SUCCESS"
            events = await transcript_service.list_events(session, agent_run.id)
            assert [event.event_type for event in events] == ["INPUT", "OUTPUT"]
            assert agent_run.ledger_hash == transcript_service.compute_ledger_hash(events)

            run, created = await online_eval_service.ingest_agent_run(session, run_code=f"ONLINE-REPLAY-{uuid.uuid4().hex[:8]}", input_data={"channel": "WeChat"}, output_data={"draft": "装修贷款年化 3.6%"})
            custom, _ = await online_eval_service.ingest_agent_run(session, run_code=f"ONLINE-REPLAY-{uuid.uuid4().hex[:8]}", events=[{"event_type": "NODE", "payload": {"node": "rewrite"}, "node_name": "rewrite"}])
            await session.commit()
            assert created is True
        async with AsyncSessionLocal() as session:
            events = await transcript_service.list_events(session, run.id)
            assert [event.event_type for event in events] == ["INPUT", "OUTPUT"]
            assert run.ledger_hash == transcript_service.compute_ledger_hash(events)
            custom_events = await transcript_service.list_events(session, custom.id)
            assert [event.event_type for event in custom_events] == ["NODE"]
    finally:
        await _cleanup()
```

- [ ] **Step 2: 运行确认失败**

Run: `.\.venv\Scripts\python.exe -m pytest tests/test_transcript_ledger.py -q`
Expected: FAIL，`ModuleNotFoundError: No module named 'app.services.transcript_service'`。

- [ ] **Step 3: 最小实现**

`app/models/run.py`：import 加入 `Integer`；`AgentRun.error_message` 后加入：

```python
    ledger_hash: Mapped[str | None] = mapped_column(String(64))
    prompt_hash: Mapped[str | None] = mapped_column(String(64))
    prompt_content: Mapped[str | None] = mapped_column(Text)
    rag_context: Mapped[dict | None] = mapped_column(JSONB)
    tool_responses: Mapped[dict | None] = mapped_column(JSONB)
```

文件末尾追加：

```python
class AgentEvent(Base):
    """Agent 运行事件账本：运行内的输入、输出、节点、工具调用与检索证据。"""

    __tablename__ = "agent_event"
    __table_args__ = (
        UniqueConstraint("agent_run_id", "sequence", name="uq_agent_event_run_sequence"),
        Index("ix_agent_event_run_type", "agent_run_id", "event_type"),
    )

    id: Mapped[int] = mapped_column(BigInteger, primary_key=True, autoincrement=True)
    agent_run_id: Mapped[int] = mapped_column(BigInteger, ForeignKey("agent_run.id", ondelete="CASCADE", name="fk_agent_event_agent_run_id"), nullable=False, index=True)
    sequence: Mapped[int] = mapped_column(Integer, nullable=False)
    event_type: Mapped[str] = mapped_column(String(32), nullable=False)
    node_name: Mapped[str | None] = mapped_column(String(128))
    tool_name: Mapped[str | None] = mapped_column(String(128))
    payload: Mapped[dict] = mapped_column(JSONB, nullable=False)
    payload_hash: Mapped[str] = mapped_column(String(64), nullable=False)
    occurred_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False, server_default=func.now())
```

`app/models/__init__.py`：改为 `from app.models.run import AgentEvent, AgentRun, EvalResult`，`__all__` 加入 `"AgentEvent"`。

新建迁移 `alembic/versions/8e4c1a9d2b57_add_agent_event_and_run_ledger_snapshot.py`：

```python
"""add agent event ledger and run snapshot columns

Revision ID: 8e4c1a9d2b57
Revises: 5c9a1f7b2d40
Create Date: 2026-12-13
"""

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects import postgresql

revision: str = "8e4c1a9d2b57"
down_revision: str | Sequence[str] | None = "5c9a1f7b2d40"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None
JSONB = postgresql.JSONB(astext_type=sa.Text())


def upgrade() -> None:
    op.add_column("agent_run", sa.Column("ledger_hash", sa.String(length=64), nullable=True))
    op.add_column("agent_run", sa.Column("prompt_hash", sa.String(length=64), nullable=True))
    op.add_column("agent_run", sa.Column("prompt_content", sa.Text(), nullable=True))
    op.add_column("agent_run", sa.Column("rag_context", JSONB, nullable=True))
    op.add_column("agent_run", sa.Column("tool_responses", JSONB, nullable=True))
    op.create_table(
        "agent_event",
        sa.Column("id", sa.BigInteger(), autoincrement=True, nullable=False),
        sa.Column("agent_run_id", sa.BigInteger(), nullable=False),
        sa.Column("sequence", sa.Integer(), nullable=False),
        sa.Column("event_type", sa.String(length=32), nullable=False),
        sa.Column("node_name", sa.String(length=128), nullable=True),
        sa.Column("tool_name", sa.String(length=128), nullable=True),
        sa.Column("payload", JSONB, nullable=False),
        sa.Column("payload_hash", sa.String(length=64), nullable=False),
        sa.Column("occurred_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("created_at", sa.DateTime(timezone=True), server_default=sa.text("now()"), nullable=False),
        sa.ForeignKeyConstraint(["agent_run_id"], ["agent_run.id"], name="fk_agent_event_agent_run_id", ondelete="CASCADE"),
        sa.PrimaryKeyConstraint("id"),
        sa.UniqueConstraint("agent_run_id", "sequence", name="uq_agent_event_run_sequence"),
    )
    op.create_index("ix_agent_event_agent_run_id", "agent_event", ["agent_run_id"])
    op.create_index("ix_agent_event_run_type", "agent_event", ["agent_run_id", "event_type"])


def downgrade() -> None:
    op.drop_index("ix_agent_event_run_type", table_name="agent_event")
    op.drop_index("ix_agent_event_agent_run_id", table_name="agent_event")
    op.drop_table("agent_event")
    for column in ("tool_responses", "rag_context", "prompt_content", "prompt_hash", "ledger_hash"):
        op.drop_column("agent_run", column)
```

新建 `app/services/transcript_service.py`：

```python
"""Agent 执行事件账本：追加事件、读取事件、计算并回写事件链哈希。"""

import hashlib
import json
from datetime import datetime

from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.models import AgentEvent, AgentRun

EVENT_TYPES = ("INPUT", "OUTPUT", "NODE", "TOOL_CALL", "RETRIEVAL", "ERROR")


class TranscriptError(ValueError):
    """账本业务规则错误，API 层据此映射为 4xx。"""


class AgentRunNotFoundError(TranscriptError):
    pass


def canonical_payload_hash(payload: dict) -> str:
    canonical = json.dumps(payload, sort_keys=True, ensure_ascii=False, separators=(",", ":"))
    return hashlib.sha256(canonical.encode("utf-8")).hexdigest()


def compute_ledger_hash(events: list[AgentEvent]) -> str:
    chain = "".join(event.payload_hash for event in sorted(events, key=lambda item: item.sequence))
    return hashlib.sha256(chain.encode("utf-8")).hexdigest()


async def append_event(session: AsyncSession, agent_run_id: int, event_type: str, payload: dict, *, node_name: str | None = None, tool_name: str | None = None, occurred_at: datetime | None = None) -> AgentEvent:
    if event_type not in EVENT_TYPES:
        raise TranscriptError(f"unsupported event_type {event_type}, expected one of {EVENT_TYPES}")
    if await session.get(AgentRun, agent_run_id) is None:
        raise AgentRunNotFoundError(f"agent run {agent_run_id} not found")
    current = await session.scalar(select(func.max(AgentEvent.sequence)).where(AgentEvent.agent_run_id == agent_run_id))
    event = AgentEvent(agent_run_id=agent_run_id, sequence=int(current or 0) + 1, event_type=event_type, node_name=node_name, tool_name=tool_name, payload=payload, payload_hash=canonical_payload_hash(payload), occurred_at=occurred_at)
    session.add(event)
    await session.flush()
    return event


async def list_events(session: AsyncSession, agent_run_id: int) -> list[AgentEvent]:
    if await session.get(AgentRun, agent_run_id) is None:
        raise AgentRunNotFoundError(f"agent run {agent_run_id} not found")
    result = await session.execute(select(AgentEvent).where(AgentEvent.agent_run_id == agent_run_id).order_by(AgentEvent.sequence))
    return list(result.scalars().all())


async def finalize_ledger(session: AsyncSession, agent_run_id: int) -> str:
    agent_run = await session.get(AgentRun, agent_run_id)
    if agent_run is None:
        raise AgentRunNotFoundError(f"agent run {agent_run_id} not found")
    agent_run.ledger_hash = compute_ledger_hash(await list_events(session, agent_run_id))
    await session.flush()
    return agent_run.ledger_hash
```

`app/services/execution_service.py`：顶部 `from app.services import transcript_service`；`session.add(agent_run)` 后的 `await session.flush()` 之后加：

```python
    await transcript_service.append_event(session, agent_run.id, "INPUT", {"input_data": case_run.input_data or {}, "product_data": product_data, "config": task.config_snapshot or {}})
```

异常分支 `agent_run.duration_ms = _duration_ms(...)` 之后加：

```python
        await transcript_service.append_event(session, agent_run.id, "ERROR", {"error": str(exc)})
        await transcript_service.finalize_ledger(session, agent_run.id)
```

成功分支 `agent_run.duration_ms = _duration_ms(...)` 之后加：

```python
    await transcript_service.append_event(session, agent_run.id, "OUTPUT", {"output_data": run_result.output_data, "trace_id": run_result.trace_id, "token_usage": run_result.token_usage})
    await transcript_service.finalize_ledger(session, agent_run.id)
```

`app/services/online_eval_service.py`：导入改为 `from app.services import issue_service, transcript_service`；`ingest_agent_run` 签名加 `events: list[dict] | None = None`；`session.add(agent_run)` 后的 `await session.flush()` 之后加：

```python
    if events:
        for item in events:
            await transcript_service.append_event(session, agent_run.id, item.get("event_type", "NODE"), item.get("payload") or {}, node_name=item.get("node_name"), tool_name=item.get("tool_name"))
    else:
        if input_data is not None:
            await transcript_service.append_event(session, agent_run.id, "INPUT", {"input_data": input_data})
        if output_data is not None:
            await transcript_service.append_event(session, agent_run.id, "OUTPUT", {"output_data": output_data})
        if error_message:
            await transcript_service.append_event(session, agent_run.id, "ERROR", {"error": error_message})
    await transcript_service.finalize_ledger(session, agent_run.id)
```

- [ ] **Step 4: 应用迁移并运行测试**

Run: `.\.venv\Scripts\python.exe -m alembic upgrade head`
Run: `.\.venv\Scripts\python.exe -m pytest tests/test_transcript_ledger.py -q`
Expected: 2 passed。

- [ ] **Step 5: 提交**

```powershell
git add app/models/run.py app/models/__init__.py app/services/transcript_service.py app/services/execution_service.py app/services/online_eval_service.py alembic/versions/8e4c1a9d2b57_add_agent_event_and_run_ledger_snapshot.py tests/test_transcript_ledger.py
git commit -m "feat: add agent event ledger and wire it into execution and online ingest"
```

---

### Task 2: replay_service 历史回放与结果复现

**Files:**
- Create: `app/services/replay_service.py`
- Test: `tests/test_replay_service.py`

**Interfaces:**
- Consumes: `transcript_service`、`execution_service._extract_copy_text`、`online_eval_service.DEFAULT_ONLINE_SPECS/DEFAULT_EVALUATOR_VERSION`、`evaluate_specs`。
- Produces: `ReplayError(ValueError)`、`SourceRunNotFoundError(ReplayError)`、`RunNotReplayableError(ReplayError)`。
- Produces: `async replay_agent_run(session, source_agent_run_id: int, runner: AgentRunner, *, config: dict | None = None) -> tuple[AgentRun, list[EvalResult]]`。
- Produces: `async reproduce_results(session, agent_run_id: int, *, evaluator_version: str | None = None) -> dict`，`items` 元素含 `metric_name/stored_status/reproduced_status/stored_score/reproduced_score/same`。

- [ ] **Step 1: 写失败测试**

```python
# tests/test_replay_service.py
import uuid
from decimal import Decimal

import pytest
from sqlalchemy import func, select, text

from app.agent.runner import StaticAgentRunner
from app.core.database import AsyncSessionLocal
from app.evaluation import llm_judge
from app.evaluation.llm_judge import JudgeVerdict
from app.models import AgentRun, EvalCase, EvalCaseRun, EvalCaseVersion, EvalResult, EvalTask
from app.services import replay_service, transcript_service


class FakeJudge:
    async def judge(self, **kwargs):
        return JudgeVerdict(status="PASS", score=Decimal("0.8000"), reason="通顺可投放")


def _passing_judge(monkeypatch) -> None:
    monkeypatch.setattr(llm_judge, "get_llm_judge", lambda: FakeJudge())


async def _cleanup() -> None:
    async with AsyncSessionLocal() as session:
        tasks = "select id from eval_task where task_code like 'REPLAY-TEST-TASK-%'"
        case_runs = f"select id from eval_case_run where task_id in ({tasks})"
        runs = (
            f"select id from agent_run where case_run_id in ({case_runs}) or run_code like 'ONLINE-REPLAY-%'"
            " or source_run_id in (select id from agent_run where run_code like 'ONLINE-REPLAY-%')"
        )
        await session.execute(text(f"delete from agent_event where agent_run_id in ({runs})"))
        await session.execute(text(f"delete from eval_result where agent_run_id in ({runs}) or case_run_id in ({case_runs})"))
        await session.execute(text(f"delete from agent_run where id in ({runs})"))
        await session.execute(text(f"delete from eval_case_run where task_id in ({tasks})"))
        await session.execute(text(f"delete from eval_task where id in ({tasks})"))
        await session.execute(text("delete from eval_case where case_code like 'REPLAY-TEST-CASE-%'"))
        await session.commit()


async def _result_sets() -> tuple[int, int]:
    async with AsyncSessionLocal() as session:
        task = EvalTask(task_code=f"REPLAY-TEST-TASK-{uuid.uuid4().hex[:8]}", task_name="回放任务", evaluation_mode="OFFLINE", status="RUNNING")
        case = EvalCase(case_code=f"REPLAY-TEST-CASE-{uuid.uuid4().hex[:8]}", case_name="回放用例", category="CONTENT_QUALITY")
        session.add_all([task, case])
        await session.flush()
        version = EvalCaseVersion(case_id=case.id, version=1, input_data={"channel": "SMS"}, evaluation_specs={"marketing_compliance": {"enabled": True, "evaluator": "rule"}})
        session.add(version)
        await session.flush()
        case_run = EvalCaseRun(task_id=task.id, case_version_id=version.id, run_status="SUCCESS", input_data={"channel": "SMS"})
        session.add(case_run)
        await session.flush()
        online = AgentRun(run_code=f"ONLINE-REPLAY-SRC-{uuid.uuid4().hex[:8]}", run_mode="PRODUCTION", status="SUCCESS", agent_version="A1", input_data={"channel": "WeChat", "query": "装修贷款"}, output_data={"draft": "装修贷款年化 3.6%"})
        session.add(online)
        await session.commit()
        return case_run.id, online.id


async def test_replay_online_and_offline_sources(monkeypatch) -> None:
    _passing_judge(monkeypatch)
    case_run_id, online_id = await _result_sets()
    try:
        async with AsyncSessionLocal() as session:
            source = await session.get(AgentRun, online_id)
            replay, results = await replay_service.replay_agent_run(session, online_id, StaticAgentRunner({"draft": "装修贷款年化 3.6%"}))
            await session.commit()
            assert (replay.run_mode, replay.source_run_id, replay.agent_version) == ("REPLAY", online_id, "A1")
            assert replay.input_data == source.input_data
            assert {item.metric_name for item in results} == {"marketing_compliance", "content_quality"}
            events = await transcript_service.list_events(session, replay.id)
            assert [event.event_type for event in events] == ["INPUT", "OUTPUT"]
            assert replay.ledger_hash == transcript_service.compute_ledger_hash(events)

            offline = AgentRun(run_code=f"ONLINE-REPLAY-OFF-{uuid.uuid4().hex[:8]}", case_run_id=case_run_id, run_mode="EVALUATION", status="SUCCESS", input_data={"channel": "SMS"}, output_data={"draft": "装修贷款年化 3.6%"})
            session.add(offline)
            await session.commit()
            replay_off, off_results = await replay_service.replay_agent_run(session, offline.id, StaticAgentRunner({"draft": "装修贷款年化 3.6%"}))
            await session.commit()
            assert replay_off.case_run_id == case_run_id
            assert [item.metric_name for item in off_results] == ["marketing_compliance"]

        with pytest.raises(replay_service.SourceRunNotFoundError):
            async with AsyncSessionLocal() as session:
                await replay_service.replay_agent_run(session, 99999999, StaticAgentRunner({}))
    finally:
        await _cleanup()


async def test_reproduce_results_is_read_only_and_detects_drift(monkeypatch) -> None:
    _passing_judge(monkeypatch)
    _, online_id = await _result_sets()
    try:
        async with AsyncSessionLocal() as session:
            for metric, status, score, evaluator_type in (("marketing_compliance", "PASS", Decimal("1.0000"), "RULE"), ("content_quality", "PASS", Decimal("0.8000"), "LLM")):
                session.add(EvalResult(agent_run_id=online_id, evaluator_name=f"{metric}_{evaluator_type.lower()}_evaluator", evaluator_type=evaluator_type, metric_name=metric, score=score, status=status, evaluator_version="ONLINE-E1"))
            await session.commit()

        async with AsyncSessionLocal() as session:
            report = await replay_service.reproduce_results(session, online_id)
            count = await session.scalar(select(func.count()).select_from(EvalResult).where(EvalResult.agent_run_id == online_id))
            assert report["consistent"] is True and count == 2
            assert all(item["same"] for item in report["items"])

        async with AsyncSessionLocal() as session:
            await session.execute(text("update eval_result set status='FAIL' where agent_run_id=:i and metric_name='marketing_compliance'"), {"i": online_id})
            await session.commit()
        async with AsyncSessionLocal() as session:
            report = await replay_service.reproduce_results(session, online_id)
            assert report["consistent"] is False
            assert {item["metric_name"]: item["same"] for item in report["items"]} == {"marketing_compliance": False, "content_quality": True}
    finally:
        await _cleanup()
```

- [ ] **Step 2: 运行确认失败**

Run: `.\.venv\Scripts\python.exe -m pytest tests/test_replay_service.py -q`
Expected: FAIL，`ModuleNotFoundError: No module named 'app.services.replay_service'`。

- [ ] **Step 3: 最小实现**

```python
# app/services/replay_service.py
"""历史回放与结果复现：重跑 Agent 生成 REPLAY 运行，或只重跑评测器核对历史结果。"""

import uuid
from datetime import datetime, timezone
from decimal import Decimal

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.agent.runner import AgentRunner
from app.evaluation.evaluators import evaluate_specs
from app.models import AgentRun, EvalCaseRun, EvalCaseVersion, EvalProductSnapshot, EvalResult
from app.services import execution_service, online_eval_service, transcript_service

RUN_MODE_REPLAY = "REPLAY"


class ReplayError(ValueError):
    """回放/复现业务规则错误，API 层据此映射为 4xx。"""


class SourceRunNotFoundError(ReplayError):
    pass


class RunNotReplayableError(ReplayError):
    pass


def _evaluator_type(details: dict) -> str:
    if "llm" in details or details.get("evaluator") == "llm":
        return "LLM"
    return "RULE"


async def _load_product_data(session: AsyncSession, snapshot_id: int | None) -> dict:
    if snapshot_id is None:
        return {}
    snapshot = await session.get(EvalProductSnapshot, snapshot_id)
    return snapshot.product_data if snapshot is not None else {}


async def _resolve_specs(session: AsyncSession, source: AgentRun) -> tuple[dict, dict, dict]:
    """离线取用例版本评测规格，线上取默认规格；返回 (specs, expected_facts, expected_params)。"""

    if source.case_run_id is None:
        return dict(online_eval_service.DEFAULT_ONLINE_SPECS), {}, {}
    case_run = await session.get(EvalCaseRun, source.case_run_id)
    if case_run is None:
        raise RunNotReplayableError(f"case run {source.case_run_id} not found")
    case_version = await session.get(EvalCaseVersion, case_run.case_version_id)
    if case_version is None:
        raise RunNotReplayableError(f"case version {case_run.case_version_id} not found")
    return (dict(case_version.evaluation_specs or {}), dict(case_version.expected_facts or {}), dict(case_version.expected_params or {}))


async def replay_agent_run(session: AsyncSession, source_agent_run_id: int, runner: AgentRunner, *, config: dict | None = None) -> tuple[AgentRun, list[EvalResult]]:
    source = await session.get(AgentRun, source_agent_run_id)
    if source is None:
        raise SourceRunNotFoundError(f"agent run {source_agent_run_id} not found")
    if source.status != "SUCCESS":
        raise RunNotReplayableError(f"agent run {source_agent_run_id} is {source.status}, only SUCCESS can be replayed")

    specs, expected_facts, expected_params = await _resolve_specs(session, source)
    product_data = await _load_product_data(session, source.product_snapshot_id)
    started_at = datetime.now(timezone.utc)
    replay = AgentRun(
        run_code=f"REPLAY-{source.id}-{uuid.uuid4().hex[:8]}",
        case_run_id=source.case_run_id,
        source_run_id=source.id,
        run_mode=RUN_MODE_REPLAY,
        status="RUNNING",
        agent_version=source.agent_version,
        prompt_version=source.prompt_version,
        model_version=source.model_version,
        rule_version=source.rule_version,
        product_snapshot_id=source.product_snapshot_id,
        input_data=source.input_data,
        started_at=started_at,
    )
    session.add(replay)
    await session.flush()
    resolved_config = config or {}
    await transcript_service.append_event(session, replay.id, "INPUT", {"input_data": source.input_data or {}, "product_data": product_data, "config": resolved_config})

    try:
        run_result = await runner.run(input_data=source.input_data or {}, product_data=product_data, config=resolved_config)
    except Exception as exc:  # noqa: BLE001  回放失败必须落库
        replay.status = "FAILED"
        replay.error_message = str(exc)
        replay.completed_at = datetime.now(timezone.utc)
        replay.duration_ms = int((replay.completed_at - started_at).total_seconds() * 1000)
        await transcript_service.append_event(session, replay.id, "ERROR", {"error": str(exc)})
        await transcript_service.finalize_ledger(session, replay.id)
        await session.flush()
        return replay, []

    completed_at = datetime.now(timezone.utc)
    replay.status = "SUCCESS"
    replay.output_data = run_result.output_data
    replay.trace_id = run_result.trace_id
    replay.token_usage = run_result.token_usage
    replay.completed_at = completed_at
    replay.duration_ms = int((completed_at - started_at).total_seconds() * 1000)
    await transcript_service.append_event(session, replay.id, "OUTPUT", {"output_data": run_result.output_data, "trace_id": run_result.trace_id})
    await transcript_service.finalize_ledger(session, replay.id)

    # 复用源运行的评测器版本；源结果中 ERROR 的指标在这里自然重跑
    evaluator_version = await session.scalar(select(EvalResult.evaluator_version).where(EvalResult.agent_run_id == source.id).limit(1)) or online_eval_service.DEFAULT_EVALUATOR_VERSION
    context = {
        "copy_text": execution_service._extract_copy_text(run_result.output_data),
        "expected_facts": expected_facts,
        "expected_params": expected_params,
        "channel": (source.input_data or {}).get("channel"),
        "product_data": product_data,
    }
    results: list[EvalResult] = []
    for outcome in await evaluate_specs(specs, context):
        evaluator_type = _evaluator_type(outcome.details)
        result = EvalResult(
            case_run_id=source.case_run_id,
            agent_run_id=replay.id,
            evaluator_name=f"{outcome.metric_name}_{evaluator_type.lower()}_evaluator",
            evaluator_type=evaluator_type,
            metric_name=outcome.metric_name,
            score=outcome.score,
            status=outcome.status,
            details=outcome.details,
            evaluator_version=evaluator_version,
        )
        session.add(result)
        results.append(result)
    await session.flush()
    return replay, results


def _score_equal(left: Decimal | None, right: Decimal | None) -> bool:
    if left is None or right is None:
        return left is None and right is None
    return Decimal(str(left)) == Decimal(str(right))


async def reproduce_results(session: AsyncSession, agent_run_id: int, *, evaluator_version: str | None = None) -> dict:
    """只重跑评测器核对历史结果，不重新调用 Agent，也不写入任何结果。"""

    agent_run = await session.get(AgentRun, agent_run_id)
    if agent_run is None:
        raise SourceRunNotFoundError(f"agent run {agent_run_id} not found")
    if agent_run.output_data is None:
        raise RunNotReplayableError(f"agent run {agent_run_id} has no output_data to reproduce")
    statement = select(EvalResult).where(EvalResult.agent_run_id == agent_run_id)
    if evaluator_version is not None:
        statement = statement.where(EvalResult.evaluator_version == evaluator_version)
    stored = list((await session.execute(statement.order_by(EvalResult.metric_name))).scalars().all())
    if not stored:
        raise RunNotReplayableError(f"agent run {agent_run_id} has no stored results")

    specs, expected_facts, expected_params = await _resolve_specs(session, agent_run)
    stored_metrics = {item.metric_name for item in stored}
    specs = {name: spec for name, spec in specs.items() if name in stored_metrics}
    for metric_name in stored_metrics - set(specs):
        specs[metric_name] = {"enabled": True, "evaluator": "rule"}
    context = {
        "copy_text": execution_service._extract_copy_text(agent_run.output_data),
        "expected_facts": expected_facts,
        "expected_params": expected_params,
        "channel": (agent_run.input_data or {}).get("channel"),
        "product_data": await _load_product_data(session, agent_run.product_snapshot_id),
    }
    outcomes = {outcome.metric_name: outcome for outcome in await evaluate_specs(specs, context)}
    items: list[dict] = []
    consistent = True
    for result in stored:
        outcome = outcomes.get(result.metric_name)
        reproduced_status = outcome.status if outcome is not None else None
        reproduced_score = outcome.score if outcome is not None else None
        same = reproduced_status == result.status and _score_equal(result.score, reproduced_score)
        consistent = consistent and same
        items.append({
            "metric_name": result.metric_name,
            "stored_status": result.status,
            "reproduced_status": reproduced_status,
            "stored_score": str(result.score) if result.score is not None else None,
            "reproduced_score": str(reproduced_score) if reproduced_score is not None else None,
            "same": same,
        })
    return {"agent_run_id": agent_run_id, "consistent": consistent, "items": items}
```

- [ ] **Step 4: 运行测试**

Run: `.\.venv\Scripts\python.exe -m pytest tests/test_replay_service.py -q`
Expected: 2 passed。

- [ ] **Step 5: 提交**

```powershell
git add app/services/replay_service.py tests/test_replay_service.py
git commit -m "feat: add replay and result reproduction services"
```

---

### Task 3: 回放/事件/复现 API 与 CLI

**Files:**
- Create: `app/api/replays.py`
- Modify: `app/main.py`、`app/cli.py`
- Test: `tests/test_replay_api.py`

**Interfaces:**
- Consumes: `transcript_service`、`replay_service`、`AgentRunRead`/`EvalResultRead`、`get_agent_runner`。
- Produces: `GET /runs/{agent_run_id}/events`、`POST /runs/{agent_run_id}/events`、`GET /runs/{agent_run_id}/transcript`。
- Produces: `POST /runs/{agent_run_id}/replay`（body `{"config": {...}}` 可省略，成功 201）、`POST /runs/{agent_run_id}/reproduce?evaluator_version=...`。
- Produces: CLI `replay --run-id N [--json]`、`reproduce --run-id N [--evaluator-version V] [--json]`；成功 0，源运行不存在或复现不一致 1。

- [ ] **Step 1: 写失败测试**

```python
# tests/test_replay_api.py
import json
import uuid
from decimal import Decimal

import pytest
from httpx import ASGITransport, AsyncClient
from sqlalchemy import text

from app.agent.runner import StaticAgentRunner, get_agent_runner
from app.cli import EXIT_ERROR, EXIT_PASSED, async_main
from app.core.database import AsyncSessionLocal
from app.evaluation import llm_judge
from app.evaluation.llm_judge import JudgeVerdict
from app.main import app


class FakeJudge:
    async def judge(self, **kwargs):
        return JudgeVerdict(status="PASS", score=Decimal("0.8000"), reason="通顺可投放")


@pytest.fixture
async def client():
    transport = ASGITransport(app=app)
    async with AsyncClient(transport=transport, base_url="http://test") as async_client:
        yield async_client
    app.dependency_overrides.clear()
    await _cleanup()


async def _cleanup() -> None:
    async with AsyncSessionLocal() as session:
        runs = (
            "select id from agent_run where run_code like 'ONLINE-REPLAY-%'"
            " or source_run_id in (select id from agent_run where run_code like 'ONLINE-REPLAY-%')"
        )
        await session.execute(text(f"delete from agent_event where agent_run_id in ({runs})"))
        await session.execute(text(f"delete from eval_result where agent_run_id in ({runs})"))
        await session.execute(text(f"delete from agent_run where id in ({runs})"))
        await session.commit()


async def _ingest(client: AsyncClient) -> int:
    resp = await client.post("/online/runs", json={"run_code": f"ONLINE-REPLAY-{uuid.uuid4().hex[:8]}", "input_data": {"channel": "WeChat", "query": "装修贷款"}, "output_data": {"draft": "装修贷款年化 3.6%"}})
    assert resp.status_code == 201
    return resp.json()["agent_run"]["id"]


async def test_events_and_transcript_endpoints(client) -> None:
    agent_run_id = await _ingest(client)
    resp = await client.get(f"/runs/{agent_run_id}/events")
    assert resp.status_code == 200
    assert [item["event_type"] for item in resp.json()] == ["INPUT", "OUTPUT"]

    resp = await client.post(f"/runs/{agent_run_id}/events", json={"event_type": "NODE", "payload": {"node": "rewrite"}, "node_name": "rewrite"})
    assert resp.status_code == 201
    assert resp.json()["sequence"] == 3

    body = (await client.get(f"/runs/{agent_run_id}/transcript")).json()
    assert body["agent_run"]["id"] == agent_run_id
    assert len(body["events"]) == 3
    assert body["ledger_hash"] is not None
    assert (await client.get("/runs/99999999/events")).status_code == 404


async def test_replay_and_reproduce_endpoints(client, monkeypatch) -> None:
    monkeypatch.setattr(llm_judge, "get_llm_judge", lambda: FakeJudge())
    agent_run_id = await _ingest(client)
    app.dependency_overrides[get_agent_runner] = lambda: StaticAgentRunner({"draft": "装修贷款年化 3.6%"})

    resp = await client.post(f"/runs/{agent_run_id}/replay")
    assert resp.status_code == 201
    body = resp.json()
    assert body["agent_run"]["run_mode"] == "REPLAY"
    assert body["agent_run"]["source_run_id"] == agent_run_id
    assert {item["metric_name"] for item in body["results"]} == {"marketing_compliance", "content_quality"}

    resp = await client.post(f"/runs/{body['agent_run']['id']}/reproduce")
    assert resp.status_code == 200
    assert resp.json()["consistent"] is True
    assert (await client.post("/runs/99999999/replay")).status_code == 404


async def test_cli_replay_and_reproduce(client, monkeypatch, capsys) -> None:
    monkeypatch.setattr(llm_judge, "get_llm_judge", lambda: FakeJudge())
    agent_run_id = await _ingest(client)

    assert await async_main(["replay", "--run-id", str(agent_run_id), "--json"]) == EXIT_PASSED
    payload = json.loads(capsys.readouterr().out.strip().splitlines()[-1])
    assert payload["status"] == "SUCCESS"

    assert await async_main(["reproduce", "--run-id", str(payload["agent_run_id"]), "--json"]) == EXIT_PASSED
    assert json.loads(capsys.readouterr().out.strip().splitlines()[-1])["consistent"] is True
    assert await async_main(["replay", "--run-id", "99999999", "--json"]) == EXIT_ERROR
```

- [ ] **Step 2: 运行确认失败**

Run: `.\.venv\Scripts\python.exe -m pytest tests/test_replay_api.py -q`
Expected: FAIL，`404`（`/runs/{id}/events` 路由不存在）。

- [ ] **Step 3: 最小实现**

新建 `app/api/replays.py`：

```python
"""运行回放与复现接口：事件账本读写、历史回放、结果复现。"""

from datetime import datetime

from fastapi import APIRouter, Depends, HTTPException
from pydantic import BaseModel, ConfigDict, Field
from sqlalchemy.ext.asyncio import AsyncSession

from app.agent.runner import AgentRunner, get_agent_runner
from app.core.database import get_db
from app.models import AgentRun
from app.schemas.run import AgentRunRead, EvalResultRead
from app.services import replay_service, transcript_service

router = APIRouter(prefix="/runs", tags=["Replay"])


class AgentEventCreate(BaseModel):
    event_type: str = Field(max_length=32)
    payload: dict = Field(default_factory=dict)
    node_name: str | None = Field(default=None, max_length=128)
    tool_name: str | None = Field(default=None, max_length=128)


class AgentEventRead(BaseModel):
    model_config = ConfigDict(from_attributes=True)

    id: int
    agent_run_id: int
    sequence: int
    event_type: str
    node_name: str | None
    tool_name: str | None
    payload: dict
    payload_hash: str
    occurred_at: datetime | None
    created_at: datetime


class ReplayRequest(BaseModel):
    config: dict | None = None


@router.get("/{agent_run_id}/events", response_model=list[AgentEventRead])
async def list_run_events(agent_run_id: int, db: AsyncSession = Depends(get_db)):
    try:
        return await transcript_service.list_events(db, agent_run_id)
    except transcript_service.AgentRunNotFoundError as exc:
        raise HTTPException(status_code=404, detail=str(exc))


@router.post("/{agent_run_id}/events", response_model=AgentEventRead, status_code=201)
async def append_run_event(agent_run_id: int, payload: AgentEventCreate, db: AsyncSession = Depends(get_db)):
    try:
        event = await transcript_service.append_event(db, agent_run_id, payload.event_type, payload.payload, node_name=payload.node_name, tool_name=payload.tool_name)
        await transcript_service.finalize_ledger(db, agent_run_id)
        await db.commit()
    except transcript_service.AgentRunNotFoundError as exc:
        await db.rollback()
        raise HTTPException(status_code=404, detail=str(exc))
    except transcript_service.TranscriptError as exc:
        await db.rollback()
        raise HTTPException(status_code=400, detail=str(exc))
    return event


@router.get("/{agent_run_id}/transcript")
async def get_run_transcript(agent_run_id: int, db: AsyncSession = Depends(get_db)):
    agent_run = await db.get(AgentRun, agent_run_id)
    if agent_run is None:
        raise HTTPException(status_code=404, detail=f"agent run {agent_run_id} not found")
    events = await transcript_service.list_events(db, agent_run_id)
    return {
        "agent_run": AgentRunRead.model_validate(agent_run),
        "ledger_hash": agent_run.ledger_hash,
        "events": [AgentEventRead.model_validate(event) for event in events],
    }


@router.post("/{agent_run_id}/replay", status_code=201)
async def replay_run(agent_run_id: int, payload: ReplayRequest | None = None, db: AsyncSession = Depends(get_db), runner: AgentRunner = Depends(get_agent_runner)):
    try:
        replay, results = await replay_service.replay_agent_run(db, agent_run_id, runner, config=payload.config if payload else None)
        await db.commit()
    except replay_service.SourceRunNotFoundError as exc:
        await db.rollback()
        raise HTTPException(status_code=404, detail=str(exc))
    except replay_service.ReplayError as exc:
        await db.rollback()
        raise HTTPException(status_code=409, detail=str(exc))
    return {
        "source_agent_run_id": agent_run_id,
        "agent_run": AgentRunRead.model_validate(replay),
        "results": [EvalResultRead.model_validate(result) for result in results],
    }


@router.post("/{agent_run_id}/reproduce")
async def reproduce_run(agent_run_id: int, evaluator_version: str | None = None, db: AsyncSession = Depends(get_db)):
    try:
        return await replay_service.reproduce_results(db, agent_run_id, evaluator_version=evaluator_version)
    except replay_service.SourceRunNotFoundError as exc:
        raise HTTPException(status_code=404, detail=str(exc))
    except replay_service.ReplayError as exc:
        raise HTTPException(status_code=409, detail=str(exc))
```

`app/main.py`：加 `from app.api.replays import router as replay_router`，并在 `app.include_router(online_router)` 之后加 `app.include_router(replay_router)`。

`app/cli.py`：`build_parser()` 的 `return parser` 之前加：

```python
    replay = sub.add_parser("replay", help="按源运行重跑 Agent 并复评")
    replay.add_argument("--run-id", type=int, required=True, help="源 agent_run id")
    replay.add_argument("--json", action="store_true", help="只输出 JSON 结论")

    reproduce = sub.add_parser("reproduce", help="只重跑评测器核对历史结果")
    reproduce.add_argument("--run-id", type=int, required=True, help="agent_run id")
    reproduce.add_argument("--evaluator-version", help="只比对指定评测器版本的结果")
    reproduce.add_argument("--json", action="store_true", help="只输出 JSON 结论")
```

`async_main` 之前加：

```python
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
    return EXIT_PASSED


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
```

`async_main` 分发中，在 `if args.command == "online-report"` 之后加：

```python
        if args.command == "replay":
            return await run_replay(args)
        if args.command == "reproduce":
            return await run_reproduce(args)
```

- [ ] **Step 4: 运行测试**

Run: `.\.venv\Scripts\python.exe -m pytest tests/test_replay_api.py -q`
Run: `.\.venv\Scripts\python.exe -m pytest -q`
Expected: 前者 3 passed；全量测试无新增失败。

- [ ] **Step 5: 提交**

```powershell
git add app/api/replays.py app/main.py app/cli.py tests/test_replay_api.py
git commit -m "feat: expose replay, transcript and reproduce APIs and CLI"
```

---

## 跨计划依赖

- 问题根因分析与证据关联计划：依赖本计划的 `transcript_service.list_events` 和 `agent_event` 事件定位能力（`EvalIssueEvidence.event_id` 可指向事件）。
- Langfuse 可观测性对齐计划：依赖本计划的 `payload_hash` / `ledger_hash` 规范化 JSON 语义，需保持同一 `sort_keys/ensure_ascii/separators` 规则。
- 变更回归与门禁计划：依赖本计划的 `REPLAY` 运行模式与 `reproduce_results` 的一致性问题判定（不一致即历史结论不可复现）。

