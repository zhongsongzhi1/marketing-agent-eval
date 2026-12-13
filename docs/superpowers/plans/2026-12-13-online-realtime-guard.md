# 线上实时质量闸门（Guard）实施计划
> **For agentic workers:** REQUIRED SUB-SKILL: Use superpowers:subagent-driven-development (recommended) or superpowers:executing-plans to implement this plan task-by-task. Steps use checkbox (`- [ ]`) syntax for tracking.

**Goal:** 为文案链路提供同步、低延迟、纯规则的实时质量闸门（PASS/BLOCK/REVIEW），可选把判定落成线上 PRODUCTION 运行与规则评测结果用于审计。
**Architecture:** 新增 `guard_service`，复用 `evaluate_specs_sync` 只跑 `marketing_compliance` 与 `sms_length`，把结论映射成 `GuardDecision`；可选复用 `online_eval_service.ingest_agent_run` / `evaluate_agent_run` 落一条 `PRODUCTION` 运行及规则结果；API 在 `/online` 下新增两个端点。全链路不调用 LLM、不新增表、不改动离线评测链路。
**Tech Stack:** Python 3.11、FastAPI、SQLAlchemy 2.x async、asyncpg、PostgreSQL、pytest（asyncio_mode=auto、session 级 event loop）。

## Global Constraints
- Windows PowerShell 5，命令统一 `.\.venv\Scripts\python.exe`；全量 `.\.venv\Scripts\python.exe -m pytest -q`，单文件加路径。
- 不新增表、不改列，**不需要 Alembic 迁移**，不得执行 `alembic revision --autogenerate`。
- Guard 只跑规则：禁止调用 `evaluate_specs`（含 LLM 分支）、`llm_judge` 或任何网络请求。
- `allowed` 语义：仅 `action == "PASS"` 为 `True`；`BLOCK` 与 `REVIEW` 均为 `False`（REVIEW 需人工复核，不得直接放行）。
- 风险等级顺序 `LOW < MEDIUM < HIGH`；等级 ≥ `GUARD_BLOCK_RISK_LEVEL` 判 `BLOCK`，低于阈值的违规判 `REVIEW`。
- 规则语义固定：禁用词 → HIGH + `RISK_001`；SMS 超长 → MEDIUM + `LEN_001`；空文案 → HIGH + `EMPTY_001`。
- 不得修改 `app/evaluation/evaluators.py`、`app/services/execution_service.py`、`app/services/online_eval_service.py` 的既有行为。
- 规则检查本身绝不抛异常；只有审计落库失败才抛 `GuardPersistError`（API 映射 500 并 rollback）。
- 配置每次调用时从 `settings` 读取，不缓存成模块常量；测试用 `monkeypatch.setattr(guard_service.settings, ...)` 覆写。
- 测试连远程 PostgreSQL，必须自清理；运行编码前缀 `ONLINE-GUARD-`；teardown 原生 SQL 先删 `eval_result` 再删 `agent_run`；用 `httpx.ASGITransport + AsyncClient`（`base_url="http://test"`）。

## File Structure
**新建：** `app/services/guard_service.py`（规则决策、配置视图、审计落库）、`tests/test_guard_service.py`（决策分支与幂等）、`tests/test_guard_api.py`（两个端点）。
**修改：** `app/core/config.py`（4 个 `GUARD_*` 配置，置于线上告警配置之后）、`.env.example`、`app/api/online.py`（guard 模型与端点）。
---

### Task 1: 闸门服务（规则决策 + 审计落库）
**Files:** Modify `app/core/config.py`、`.env.example`；Create `app/services/guard_service.py`；Test `tests/test_guard_service.py`。
**Interfaces:**
- Consumes: `settings`、`DEFAULT_FORBIDDEN_WORDS`、`evaluate_specs_sync`、`online_eval_service.ingest_agent_run` / `evaluate_agent_run`、`AgentRun`、`EvalResult`。
- Produces: `GuardDecision(allowed, action, risk_level, violations: list[dict], latency_ms)`，violation 形如 `{"rule_code", "metric", "matched_content": list[str], "risk_level", "reason"}`；`check_text(text, *, channel=None)`、`guard_config()`、`rule_specs()`、`forbidden_words()`、`GuardPersistError(ValueError)`。
- Produces: `async check_and_record(session, text, *, channel=None, run_code=None, input_data=None, trace_id=None, agent_version=None) -> tuple[GuardDecision, AgentRun | None, list[EvalResult]]`；`run_code` 为空不落库，非空时写一条 `PRODUCTION`/`SUCCESS`、`output_data={"draft": text}` 的运行并只按 `rule_specs()` 评测，重复 `run_code` 复用原运行且结果列表为空。
- [ ] **Step 1: 写失败测试**
```python
# tests/test_guard_service.py
import uuid
import pytest
from sqlalchemy import func, select, text
from app.core.database import AsyncSessionLocal
from app.models import EvalResult
from app.services import guard_service
BLOCKED_TEXT = "百分百下款，零风险，装修贷款随借随还"
SMS_LONG_TEXT = "装修贷款年化 3.6%，额度最高 50 万，随借随还，提前还款无违约金。" * 3
@pytest.fixture(autouse=True)
def _default_guard_settings(monkeypatch):
    for key, value in (("GUARD_ENABLED", True), ("GUARD_BLOCK_RISK_LEVEL", "HIGH"), ("GUARD_REVIEW_CHANNEL_MAX_CHARS", 70), ("GUARD_FORBIDDEN_WORDS", None)):
        monkeypatch.setattr(guard_service.settings, key, value)
async def _cleanup() -> None:
    async with AsyncSessionLocal() as session:
        await session.execute(text("delete from eval_result where agent_run_id in (select id from agent_run where run_code like 'ONLINE-GUARD-%')"))
        await session.execute(text("delete from agent_run where run_code like 'ONLINE-GUARD-%'"))
        await session.commit()
def test_pass_empty_and_disabled(monkeypatch):
    passed = guard_service.check_text("装修贷款年化 3.6%", channel="WeChat")
    assert (passed.allowed, passed.action, passed.risk_level, passed.violations) == (True, "PASS", None, [])
    empty = guard_service.check_text("   ", channel="WeChat")
    assert (empty.action, empty.risk_level, empty.violations[0]["rule_code"], empty.violations[0]["reason"]) == ("BLOCK", "HIGH", "EMPTY_001", "空文案")
    monkeypatch.setattr(guard_service.settings, "GUARD_ENABLED", False)
    assert guard_service.check_text(BLOCKED_TEXT, channel="SMS").action == "PASS"
def test_block_review_and_custom_words(monkeypatch):
    blocked = guard_service.check_text(BLOCKED_TEXT, channel="WeChat")
    assert (blocked.allowed, blocked.risk_level, blocked.violations[0]["rule_code"]) == (False, "HIGH", "RISK_001")
    assert sorted(blocked.violations[0]["matched_content"]) == sorted(["百分百下款", "零风险"])
    review = guard_service.check_text(SMS_LONG_TEXT, channel="SMS")
    assert (review.allowed, review.action, review.violations[0]["metric"], review.violations[0]["risk_level"]) == (False, "REVIEW", "sms_length", "MEDIUM")
    assert guard_service.check_text(SMS_LONG_TEXT, channel="WeChat").action == "PASS"
    monkeypatch.setattr(guard_service.settings, "GUARD_BLOCK_RISK_LEVEL", "MEDIUM")
    assert guard_service.check_text(SMS_LONG_TEXT, channel="SMS").action == "BLOCK"
    monkeypatch.setattr(guard_service.settings, "GUARD_FORBIDDEN_WORDS", "绝对下款，秒批")
    assert guard_service.check_text("绝对下款", channel="WeChat").violations[0]["matched_content"] == ["绝对下款"]
async def test_check_and_record_persists_once():
    run_code = f"ONLINE-GUARD-{uuid.uuid4().hex[:8]}"
    try:
        async with AsyncSessionLocal() as session:
            decision, agent_run, results = await guard_service.check_and_record(session, SMS_LONG_TEXT, channel="SMS", run_code=run_code, input_data={"query": "装修贷款"}, trace_id="wf-guard", agent_version="A1")
            await session.commit()
            assert (decision.action, agent_run.run_mode, agent_run.status, agent_run.output_data) == ("REVIEW", "PRODUCTION", "SUCCESS", {"draft": SMS_LONG_TEXT})
            assert {(item.metric_name, item.status) for item in results} == {("marketing_compliance", "PASS"), ("sms_length", "FAIL")}
            first_run_id = agent_run.id
        async with AsyncSessionLocal() as session:
            again, same_run, again_results = await guard_service.check_and_record(session, SMS_LONG_TEXT, channel="SMS", run_code=run_code)
            await session.commit()
            assert (again.action, same_run.id, again_results) == ("REVIEW", first_run_id, [])
            assert await session.scalar(select(func.count()).select_from(EvalResult).where(EvalResult.agent_run_id == first_run_id)) == 2
    finally:
        await _cleanup()
async def test_never_raises_and_skips_db_without_run_code(monkeypatch):
    async with AsyncSessionLocal() as session:
        assert (await guard_service.check_and_record(session, "装修贷款年化 3.6%", channel="WeChat"))[1:] == (None, [])
    async def _boom(*args, **kwargs):
        raise RuntimeError("evaluator down")
    monkeypatch.setattr(guard_service.online_eval_service, "evaluate_agent_run", _boom)
    run_code = f"ONLINE-GUARD-{uuid.uuid4().hex[:8]}"
    try:
        async with AsyncSessionLocal() as session:
            decision, agent_run, results = await guard_service.check_and_record(session, BLOCKED_TEXT, channel="WeChat", run_code=run_code)
            await session.commit()
            assert (decision.action, agent_run.run_code, results) == ("BLOCK", run_code, [])
    finally:
        await _cleanup()
```
- [ ] **Step 2: 运行确认失败**
Run: `.\.venv\Scripts\python.exe -m pytest tests/test_guard_service.py -q`
Expected: FAIL，`ModuleNotFoundError: No module named 'app.services.guard_service'`。
- [ ] **Step 3: 完整实现**
`app/core/config.py` 在 `ALERT_WINDOW_MINUTES: int = 60` 之后加入：
```python
    # 线上实时质量闸门：同步规则检查（禁用词 + 渠道长度），不调用 LLM
    GUARD_ENABLED: bool = True
    GUARD_BLOCK_RISK_LEVEL: str = "HIGH"
    GUARD_REVIEW_CHANNEL_MAX_CHARS: int = 70
    GUARD_FORBIDDEN_WORDS: str | None = None  # 逗号分隔，空则用 DEFAULT_FORBIDDEN_WORDS
```
`.env.example` 末尾追加同样四项：`GUARD_ENABLED=true`、`GUARD_BLOCK_RISK_LEVEL=HIGH`、`GUARD_REVIEW_CHANNEL_MAX_CHARS=70`、`GUARD_FORBIDDEN_WORDS=`。
新建 `app/services/guard_service.py`：
```python
"""线上实时质量闸门：同步规则检查（合规 + 渠道长度），只跑规则、不调 LLM。"""
import logging
import time
from dataclasses import dataclass, field
from sqlalchemy.ext.asyncio import AsyncSession
from app.core.config import settings
from app.evaluation.evaluators import DEFAULT_FORBIDDEN_WORDS, evaluate_specs_sync
from app.models import AgentRun, EvalResult
from app.services import online_eval_service
ACTION_PASS, ACTION_BLOCK, ACTION_REVIEW = "PASS", "BLOCK", "REVIEW"
RISK_ORDER = {"LOW": 1, "MEDIUM": 2, "HIGH": 3}
logger = logging.getLogger("app.guard")

class GuardPersistError(ValueError):
    """审计落库失败；规则结论仍可用，API 层据此返回 500。"""

@dataclass
class GuardDecision:
    allowed: bool
    action: str
    risk_level: str | None
    violations: list[dict] = field(default_factory=list)
    latency_ms: float = 0.0

def forbidden_words() -> list[str]:
    raw = (settings.GUARD_FORBIDDEN_WORDS or "").replace("，", ",")
    return [item.strip() for item in raw.split(",") if item.strip()] or list(DEFAULT_FORBIDDEN_WORDS)

def rule_specs() -> dict[str, dict]:
    return {"marketing_compliance": {"enabled": True, "evaluator": "rule", "config": {"forbidden_words": forbidden_words()}}, "sms_length": {"enabled": True, "evaluator": "rule", "config": {"max_chars": int(settings.GUARD_REVIEW_CHANNEL_MAX_CHARS)}}}

def guard_config() -> dict:
    return {"enabled": bool(settings.GUARD_ENABLED), "block_risk_level": str(settings.GUARD_BLOCK_RISK_LEVEL).upper(), "review_channel_max_chars": int(settings.GUARD_REVIEW_CHANNEL_MAX_CHARS), "forbidden_word_count": len(forbidden_words())}

def _risk_rank(level: str | None) -> int:
    return RISK_ORDER.get(str(level or "").upper(), 0)

def _violation(outcome, text: str) -> dict | None:
    if outcome.status != "FAIL":
        return None
    details = outcome.details or {}
    if outcome.metric_name == "marketing_compliance":
        return {"rule_code": "RISK_001", "metric": outcome.metric_name, "matched_content": [str(word) for word in details.get("matched_content") or []], "risk_level": "HIGH", "reason": details.get("reason") or "检测到违规营销表达"}
    return {"rule_code": "LEN_001", "metric": outcome.metric_name, "matched_content": [text], "risk_level": "MEDIUM", "reason": details.get("reason") or "渠道文案超长"}

def check_text(text: str, *, channel: str | None = None) -> GuardDecision:
    """禁用词命中 BLOCK，渠道超长 REVIEW，其余 PASS。"""
    started = time.perf_counter()
    elapsed = lambda: round((time.perf_counter() - started) * 1000, 3)  # noqa: E731
    if not settings.GUARD_ENABLED:
        return GuardDecision(True, ACTION_PASS, None, [], elapsed())
    if not text or not text.strip():
        empty = {"rule_code": "EMPTY_001", "metric": "input_text", "matched_content": [], "risk_level": "HIGH", "reason": "空文案"}
        return GuardDecision(False, ACTION_BLOCK, "HIGH", [empty], elapsed())
    context = {"copy_text": text, "expected_facts": {}, "expected_params": {}, "channel": channel, "product_data": {}}
    violations = [item for item in (_violation(outcome, text) for outcome in evaluate_specs_sync(rule_specs(), context)) if item is not None]
    risk_level = max((item["risk_level"] for item in violations), key=_risk_rank, default=None)
    threshold = RISK_ORDER.get(str(settings.GUARD_BLOCK_RISK_LEVEL).upper(), RISK_ORDER["HIGH"])
    action = ACTION_BLOCK if _risk_rank(risk_level) >= threshold else (ACTION_REVIEW if violations else ACTION_PASS)
    return GuardDecision(action == ACTION_PASS, action, risk_level, violations, elapsed())

async def check_and_record(session: AsyncSession, text: str, *, channel: str | None = None, run_code: str | None = None, input_data: dict | None = None, trace_id: str | None = None, agent_version: str | None = None) -> tuple[GuardDecision, AgentRun | None, list[EvalResult]]:
    """run_code 非空时顺带落一条 PRODUCTION 运行与规则结果，否则只给结论。"""
    decision = check_text(text, channel=channel)
    if not run_code:
        return decision, None, []
    run_input = {"channel": channel, **(input_data or {})}
    try:
        agent_run, _ = await online_eval_service.ingest_agent_run(session, run_code=run_code, status="SUCCESS", input_data={key: value for key, value in run_input.items() if value is not None}, output_data={"draft": text}, trace_id=trace_id, agent_version=agent_version)
    except Exception as exc:  # noqa: BLE001  落库失败交由 API 映射 500
        logger.exception("guard persist failed", extra={"run_code": run_code})
        raise GuardPersistError(f"guard persist failed for {run_code}: {exc}") from exc
    try:
        results = await online_eval_service.evaluate_agent_run(session, agent_run.id, specs=rule_specs())
    except Exception:  # noqa: BLE001  评测失败不影响闸门结论，运行记录已落库
        logger.exception("guard evaluate failed", extra={"run_code": run_code})
        return decision, agent_run, []
    return decision, agent_run, results
```
- [ ] **Step 4: 运行测试确认通过**
Run: `.\.venv\Scripts\python.exe -m pytest tests/test_guard_service.py -q` → Expected: 4 passed。
- [ ] **Step 5: 提交**
```powershell
git add app/core/config.py .env.example app/services/guard_service.py tests/test_guard_service.py
git commit -m "feat: add online guard rule decisions and audit persistence"
```
---

### Task 2: Guard API 端点
**Files:** Modify `app/api/online.py`、`app/services/guard_service.py`；Test `tests/test_guard_api.py`。
**Interfaces:**
- Consumes: `guard_service.check_and_record` / `guard_config` / `GuardPersistError`、`get_db`、`asdict`；Produces `generate_run_code() -> str`（`ONLINE-GUARD-<时间戳>-<6 位 hex>`）。
- Produces: `POST /online/guard`（body `{text, channel?, run_code?, persist?}`，200）→ `{allowed, action, risk_level, violations, latency_ms, agent_run_id}`，`persist=true` 且无 `run_code` 时用 `generate_run_code()`；`GET /online/guard/config`（200）→ `{enabled, block_risk_level, review_channel_max_chars, forbidden_word_count}`，不含完整词表；`text` 缺失/空串/纯空白 → 422；`GuardPersistError` → 500 并 rollback。
- [ ] **Step 1: 写失败测试**
```python
# tests/test_guard_api.py
import uuid
import pytest
from httpx import ASGITransport, AsyncClient
from sqlalchemy import text
from app.core.database import AsyncSessionLocal
from app.evaluation.evaluators import DEFAULT_FORBIDDEN_WORDS
from app.main import app
from app.services import guard_service
BLOCKED_TEXT = "百分百下款，零风险，装修贷款随借随还"
SMS_LONG_TEXT = "装修贷款年化 3.6%，额度最高 50 万，随借随还，提前还款无违约金。" * 3
@pytest.fixture(autouse=True)
def _default_guard_settings(monkeypatch):
    for key, value in (("GUARD_ENABLED", True), ("GUARD_BLOCK_RISK_LEVEL", "HIGH"), ("GUARD_REVIEW_CHANNEL_MAX_CHARS", 70), ("GUARD_FORBIDDEN_WORDS", None)):
        monkeypatch.setattr(guard_service.settings, key, value)
@pytest.fixture
async def client():
    transport = ASGITransport(app=app)
    async with AsyncClient(transport=transport, base_url="http://test") as async_client:
        yield async_client
    await _cleanup()
async def _cleanup() -> None:
    async with AsyncSessionLocal() as session:
        await session.execute(text("delete from eval_result where agent_run_id in (select id from agent_run where run_code like 'ONLINE-GUARD-%')"))
        await session.execute(text("delete from agent_run where run_code like 'ONLINE-GUARD-%'"))
        await session.commit()
async def test_guard_decision_blank_text_config_and_500(client, monkeypatch):
    body = (await client.post("/online/guard", json={"text": BLOCKED_TEXT, "channel": "WeChat"})).json()
    assert (body["allowed"], body["action"], body["risk_level"], body["agent_run_id"]) == (False, "BLOCK", "HIGH", None)
    assert body["violations"][0]["metric"] == "marketing_compliance"
    for payload in ({"text": ""}, {"text": "   "}, {}):
        assert (await client.post("/online/guard", json=payload)).status_code == 422
    config = (await client.get("/online/guard/config")).json()
    assert config == {"enabled": True, "block_risk_level": "HIGH", "review_channel_max_chars": 70, "forbidden_word_count": len(DEFAULT_FORBIDDEN_WORDS)}
    async def _boom(*args, **kwargs):
        raise guard_service.GuardPersistError("database unavailable")
    monkeypatch.setattr(guard_service, "check_and_record", _boom)
    assert (await client.post("/online/guard", json={"text": BLOCKED_TEXT, "persist": True})).status_code == 500
async def test_guard_persist_idempotent_and_generated_run_code(client):
    generated = (await client.post("/online/guard", json={"text": SMS_LONG_TEXT, "channel": "SMS", "persist": True})).json()
    assert (generated["action"], generated["agent_run_id"] is not None) == ("REVIEW", True)
    payload = {"text": BLOCKED_TEXT, "channel": "WeChat", "run_code": f"ONLINE-GUARD-{uuid.uuid4().hex[:8]}", "persist": True}
    first, second = await client.post("/online/guard", json=payload), await client.post("/online/guard", json=payload)
    assert first.status_code == second.status_code == 200
    assert first.json()["agent_run_id"] == second.json()["agent_run_id"]
    async with AsyncSessionLocal() as session:
        row = (await session.execute(text("select run_code, run_mode from agent_run where id = :i"), {"i": generated["agent_run_id"]})).one()
        count = await session.scalar(text("select count(*) from eval_result where agent_run_id = :i"), {"i": first.json()["agent_run_id"]})
    assert (row.run_code.startswith("ONLINE-GUARD-"), row.run_mode, count) == (True, "PRODUCTION", 1)
```
- [ ] **Step 2: 运行确认失败**
Run: `.\.venv\Scripts\python.exe -m pytest tests/test_guard_api.py -q`
Expected: FAIL，`POST /online/guard` 返回 404（路由不存在）。
- [ ] **Step 3: 完整实现**
`app/services/guard_service.py`：`import time` 之前加 `import uuid` 与 `from datetime import datetime, timezone`，末尾追加：
```python
def generate_run_code() -> str:
    return f"ONLINE-GUARD-{datetime.now(timezone.utc):%Y%m%d%H%M%S}-{uuid.uuid4().hex[:6]}"
```
`app/api/online.py`：`from datetime import datetime` 之前加 `from dataclasses import asdict`；`from pydantic import BaseModel, Field` 改为 `from pydantic import BaseModel, Field, field_validator`；`from app.services import online_eval_service, report_service` 改为 `from app.services import guard_service, online_eval_service, report_service`。在 `class PromoteIssuesRead(BaseModel)` 块之后插入：
```python
class GuardCheckRequest(BaseModel):
    text: str = Field(min_length=1, description="待检查文案")
    channel: str | None = None
    run_code: str | None = Field(default=None, max_length=64)
    persist: bool = False
    @field_validator("text")
    @classmethod
    def _not_blank(cls, value: str) -> str:
        if not value.strip():
            raise ValueError("text 不能为空")
        return value
```
文件末尾追加：
```python
@router.post("/guard")
async def guard_check(payload: GuardCheckRequest, db: AsyncSession = Depends(get_db)):
    """同步规则闸门：合规与渠道长度，默认只返回结论不落库。"""
    run_code = (payload.run_code or guard_service.generate_run_code()) if payload.persist else None
    try:
        decision, agent_run, _results = await guard_service.check_and_record(db, payload.text, channel=payload.channel, run_code=run_code)
        await db.commit()
    except guard_service.GuardPersistError as exc:
        await db.rollback()
        raise HTTPException(status_code=500, detail=str(exc))
    return {**asdict(decision), "agent_run_id": agent_run.id if agent_run is not None else None}
@router.get("/guard/config")
async def get_guard_config():
    """闸门当前配置：只暴露阈值与词表数量，不返回完整禁用词。"""
    return guard_service.guard_config()
```
- [ ] **Step 4: 运行测试确认通过**
Run: `.\.venv\Scripts\python.exe -m pytest tests/test_guard_api.py -q` → 2 passed。
Run: `.\.venv\Scripts\python.exe -m pytest -q` → 全量无新增失败（`test_online_eval.py`、`test_product_accuracy.py` 保持通过）。
- [ ] **Step 5: 提交**
```powershell
git add app/api/online.py app/services/guard_service.py tests/test_guard_api.py
git commit -m "feat: expose online guard check and config endpoints"
```

## 跨计划依赖
- `2026-12-13-transcript-ledger-and-replay.md`：guard 落库走 `ingest_agent_run`，账本计划落地后会自动补 `INPUT`/`OUTPUT` 事件并 `finalize_ledger`；本计划无需改动，但同步链路会多几次同 session 写语句。
- 问题根因分析计划：审计运行编码前缀固定 `ONLINE-GUARD-`，且只产生 `marketing_compliance` / `sms_length` 结果，作为问题沉淀与根因证据输入。
- 变更回归与门禁计划：需复用本计划的 `RISK_ORDER`、`GUARD_BLOCK_RISK_LEVEL`、`GUARD_REVIEW_CHANNEL_MAX_CHARS` 语义，保证线上拦截与离线门禁一致。
- Langfuse 可观测性计划：guard 只透传调用方 `trace_id`，不自行生成 trace，避免单次业务请求出现两条链路。
