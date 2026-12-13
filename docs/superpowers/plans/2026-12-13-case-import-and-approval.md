# 用例批量导入与审核流实施计划

> **For agentic workers:** REQUIRED SUB-SKILL: Use superpowers:subagent-driven-development (recommended) or superpowers:executing-plans to implement this plan task-by-task. Steps use checkbox (`- [ ]`) syntax for tracking.

**Goal:** 支持用例批量导入、线上运行沉淀候选用例与人工审核，并让数据集只接纳审核通过的用例版本。

**Architecture:** 把 `eval_case_version.approval_status` 默认值改为 `APPROVED`（历史 PENDING 回填），人工创建天然已审核，导入/沉淀显式写 PENDING；新增 `case_import_service` 逐条隔离处理；审核走 `PENDING → APPROVED|REJECTED` 单向流转；`add_case` 拒绝非 APPROVED 版本。

**Tech Stack:** Python 3.11、FastAPI、SQLAlchemy 2.x async、asyncpg、Alembic、PostgreSQL、pytest（asyncio_mode=auto、session 级 loop）。

## Global Constraints

- 命令统一 `.\.venv\Scripts\python.exe` 开头；全量测试 `.\.venv\Scripts\python.exe -m pytest -q`（当前 96 条全绿）。
- 只改 `server_default` 时 autogenerate 检测不到，必须手写迁移；先 `.\.venv\Scripts\python.exe -m alembic upgrade head` 再跑测试，否则 `add_case` 新校验会让现有用例测试全红。
- 服务层首参 `AsyncSession`，业务异常继承 `ValueError`；API 映射 404 不存在 / 409 状态冲突 / 400 参数错误。
- 审核只允许 `PENDING → APPROVED|REJECTED`，已审核版本再审核返回 409。
- 导入/沉淀写入的版本 `approval_status` 一律 `PENDING`；人工与手工创建默认 `APPROVED`。
- 导入单批上限 200（超限 422），单条失败只进 `failed`，不影响同批其他条。
- 测试用 `httpx.ASGITransport + AsyncClient`，连远程 PostgreSQL 必须自清理；前缀 `IMPORT-`、`APPROVE-`、`CAND-`（`agent_run.run_code` 用 `CAND-RUN-`）。

## File Structure

**新建：** `alembic/versions/7b3e9c41d5a2_approve_case_version_by_default.py`、`app/services/case_import_service.py`、`app/api/run_cases.py`、`tests/test_case_approval.py`、`tests/test_case_import.py`、`tests/test_case_api_flow.py`、`tests/test_case_cli.py`。

**修改：** `app/models/case.py`、`app/services/case_service.py`（`create_version` 加参数、`set_approval_status`、`list_cases` 过滤）、`app/services/dataset_service.py`（`add_case` 校验）、`app/api/datasets.py`、`app/schemas/case.py`、`app/api/cases.py`、`app/main.py`、`app/cli.py`、`tests/test_case_api.py:48`。

---

### Task 1: 审核默认值与数据集准入

**Files:**
- Modify: `app/models/case.py:99-102`、`app/services/case_service.py:106-146`、`app/services/dataset_service.py:167-195`、`app/api/datasets.py:142-165`、`tests/test_case_api.py:48`
- Create: `alembic/versions/7b3e9c41d5a2_approve_case_version_by_default.py`、`tests/test_case_approval.py`

**Interfaces:**
- Produces: `eval_case_version.approval_status` 默认 `'APPROVED'`（历史 PENDING 回填）；`create_version(..., approval_status="APPROVED", created_by=None)`。
- Produces: `CaseVersionNotApprovedError(DatasetServiceError)`；`add_case` 对非 APPROVED 版本抛 `DatasetServiceError`（API 400）。

- [ ] **Step 1: 写失败测试**

```python
# tests/test_case_approval.py
import uuid

from sqlalchemy import text

from app.core.database import AsyncSessionLocal
from app.services import case_service, dataset_service


async def test_approval_default_and_dataset_gate() -> None:
    try:
        async with AsyncSessionLocal() as s:
            assert "'APPROVED'" in await s.scalar(text(
                "select column_default from information_schema.columns where"
                " table_name='eval_case_version' and column_name='approval_status'"))
            case = await case_service.create_case(s, case_code=f"APPROVE-C-{uuid.uuid4().hex[:8]}",
                                                  case_name="审核用例", category="CONTENT_QUALITY")
            ds = await dataset_service.create_dataset(s, dataset_code=f"APPROVE-DS-{uuid.uuid4().hex[:8]}",
                                                      dataset_name="审核集")
            dv = await dataset_service.create_version(s, ds.id, version="V1")
            pending = await case_service.create_version(s, case.id, input_data={"channel": "SMS"},
                                                        approval_status="PENDING")
            await s.commit()
            try:
                await dataset_service.add_case(s, dv.id, pending.id)
                raise AssertionError("pending version must be rejected")
            except dataset_service.CaseVersionNotApprovedError as exc:
                assert "only APPROVED" in str(exc)
    finally:
        async with AsyncSessionLocal() as s:
            await s.execute(text("delete from eval_dataset where dataset_code like 'APPROVE-DS-%'"))
            await s.execute(text("delete from eval_case where case_code like 'APPROVE-%'"))
            await s.commit()
```

- [ ] **Step 2: 确认失败**

Run: `.\.venv\Scripts\python.exe -m pytest tests/test_case_approval.py -q` → FAIL：默认值不含 `APPROVED`，且 `create_version()` 不认 `approval_status`。

- [ ] **Step 3: 完整实现**

`app/models/case.py`：

```python
    # PENDING / APPROVED / REJECTED
    approval_status: Mapped[str] = mapped_column(String(32), nullable=False, server_default="APPROVED")
```

`alembic/versions/7b3e9c41d5a2_approve_case_version_by_default.py`：

```python
"""approve case version by default

Revision ID: 7b3e9c41d5a2
Revises: 5c9a1f7b2d40
Create Date: 2026-12-13
"""

import sqlalchemy as sa
from alembic import op

revision = "7b3e9c41d5a2"
down_revision = "5c9a1f7b2d40"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.alter_column("eval_case_version", "approval_status", existing_type=sa.String(length=32),
                    existing_nullable=False, server_default="APPROVED")
    op.execute("update eval_case_version set approval_status = 'APPROVED' where approval_status = 'PENDING'")


def downgrade() -> None:
    op.alter_column("eval_case_version", "approval_status", existing_type=sa.String(length=32),
                    existing_nullable=False, server_default="PENDING")
```

`app/services/case_service.py`：`create_version` 在 `source: str = "MANUAL"` 后加 `approval_status: str = "APPROVED",`，构造 `EvalCaseVersion` 时加 `approval_status=approval_status,`。

`app/services/dataset_service.py`：导入 `EvalCaseVersion`，新增 `class CaseVersionNotApprovedError(DatasetServiceError): pass`，在 `add_case` 的 `_ensure_draft(version)` 之后插入：

```python
    approval_status = await session.scalar(
        select(EvalCaseVersion.approval_status).where(EvalCaseVersion.id == case_version_id))
    if approval_status is None:
        raise DatasetServiceError(f"case version {case_version_id} not found")
    if approval_status != "APPROVED":
        raise CaseVersionNotApprovedError(
            f"case version {case_version_id} is {approval_status}, only APPROVED is allowed")
```

`app/api/datasets.py` 的 `add_case_version` 在 `except VersionNotDraftError` 后补（`DatasetServiceError` 加入导入）：

```python
    except DatasetServiceError as exc:
        await db.rollback()
        raise _to_http_error(exc)
```

`tests/test_case_api.py:48` 改为 `assert first["approval_status"] == "APPROVED"`。

- [ ] **Step 4: 迁移并验证**

Run: `.\.venv\Scripts\python.exe -m alembic upgrade head`，再 `.\.venv\Scripts\python.exe -m pytest tests/test_case_approval.py tests/test_case_api.py tests/test_dataset_api.py tests/test_dataset_publish.py -q` → 13 passed。

- [ ] **Step 5: 全量回归并提交**

Run: `.\.venv\Scripts\python.exe -m pytest -q` → 97 passed（96 + 新增 1）。

```bash
git add app/models/case.py app/services/case_service.py app/services/dataset_service.py app/api/datasets.py alembic/versions/7b3e9c41d5a2_approve_case_version_by_default.py tests/test_case_approval.py tests/test_case_api.py
git commit -m "feat: default case version approval to approved and gate dataset links"
```

---

### Task 2: 导入与沉淀服务

**Files:**
- Create: `app/services/case_import_service.py`、`tests/test_case_import.py`

**Interfaces:**
- Consumes: `case_service.create_case`、`case_service.create_version(..., approval_status=..., created_by=...)`（Task 1）。
- Produces: `CaseImportError(ValueError)`、`AgentRunNotFoundError`、`CandidateCaseExistsError`（后两者继承 `CaseImportError`）。
- Produces: `async import_cases(session, payloads, *, source="IMPORTED", created_by=None) -> dict`，键 `created[{index,case_code,case_id,case_version_id}]`、`skipped[{index,case_code}]`、`failed[{index,case_code,error}]`。
- Produces: `async create_candidate_case_from_run(session, agent_run_id, *, case_code=None, case_name=None, category="CONTENT_QUALITY") -> tuple[EvalCase, EvalCaseVersion]`。

- [ ] **Step 1: 写失败测试**

```python
# tests/test_case_import.py
import uuid

from sqlalchemy import select, text

from app.core.database import AsyncSessionLocal
from app.models import EvalCaseTag, EvalCaseVersion
from app.services import case_import_service


async def test_import_batch_isolation_and_skip() -> None:
    suffix = uuid.uuid4().hex[:6]
    code, existing = f"IMPORT-{suffix}-A", f"IMPORT-{suffix}-B"
    payload = {"case_code": code, "case_name": "导入用例", "category": "CONTENT_QUALITY",
               "input_data": {"channel": "SMS"}, "tags": ["golden", "golden"]}
    try:
        async with AsyncSessionLocal() as s:
            await case_import_service.import_cases(s, [{**payload, "case_code": existing}])
            result = await case_import_service.import_cases(
                s, [payload, payload, {"case_code": f"IMPORT-{suffix}-C"}], created_by="tester")
            await s.commit()
            assert [i["case_code"] for i in result["created"]] == [code]
            assert [i["case_code"] for i in result["skipped"]] == [existing]
            assert [i["index"] for i in result["failed"]] == [1, 2]
            assert "input_data is required" in result["failed"][1]["error"]
            case_id = result["created"][0]["case_id"]
            version = (await s.execute(
                select(EvalCaseVersion).where(EvalCaseVersion.case_id == case_id))).scalar_one()
            tags = (await s.execute(select(EvalCaseTag.tag).where(EvalCaseTag.case_id == case_id))).scalars().all()
            assert (version.source, version.approval_status, version.created_by, tags) == (
                "IMPORTED", "PENDING", "tester", ["golden"])
    finally:
        async with AsyncSessionLocal() as s:
            await s.execute(text("delete from eval_case where case_code like 'IMPORT-%'"))
            await s.commit()
```

- [ ] **Step 2: 确认失败**

Run: `.\.venv\Scripts\python.exe -m pytest tests/test_case_import.py -q` → FAIL：`ModuleNotFoundError: No module named 'app.services.case_import_service'`。

- [ ] **Step 3: 完整实现**

```python
"""用例批量导入与线上运行沉淀：逐条独立处理，单条失败不影响整批。"""

import uuid

from sqlalchemy import select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession

from app.models import AgentRun, EvalCase, EvalCaseTag, EvalCaseVersion
from app.services import case_service

_FIELDS = ("business_context", "expected_behavior", "expected_params",
           "expected_facts", "evaluation_specs")


class CaseImportError(ValueError):
    """导入/沉淀的业务异常。"""


class AgentRunNotFoundError(CaseImportError): pass
class CandidateCaseExistsError(CaseImportError): pass


def _parse(payload: dict) -> dict:
    if not isinstance(payload, dict):
        raise CaseImportError("case item must be an object")
    for field in ("case_code", "case_name", "category"):
        value = payload.get(field)
        if not isinstance(value, str) or not value.strip():
            raise CaseImportError(f"{field} is required")
    if not isinstance(payload.get("input_data"), dict) or not payload["input_data"]:
        raise CaseImportError("input_data is required")
    snapshot_id = payload.get("product_snapshot_id")
    if snapshot_id is not None and not isinstance(snapshot_id, int):
        raise CaseImportError("product_snapshot_id must be an integer")
    tags = payload.get("tags") or []
    if not isinstance(tags, list) or not all(isinstance(t, str) and t.strip() for t in tags):
        raise CaseImportError("tags must be a list of non-empty strings")
    for field in _FIELDS:
        if payload.get(field) is not None and not isinstance(payload[field], dict):
            raise CaseImportError(f"{field} must be an object")
    return {**payload, "product_snapshot_id": snapshot_id,
            "tags": list(dict.fromkeys(t.strip() for t in tags))}


async def import_cases(session: AsyncSession, payloads: list[dict], *,
                       source: str = "IMPORTED", created_by: str | None = None) -> dict:
    created, skipped, failed, seen = [], [], [], set()
    for index, payload in enumerate(payloads):
        raw_code = payload.get("case_code") if isinstance(payload, dict) else None
        try:
            item = _parse(payload)
        except CaseImportError as exc:
            failed.append({"index": index, "case_code": raw_code, "error": str(exc)})
            continue
        case_code = item["case_code"]
        if case_code in seen:
            failed.append({"index": index, "case_code": case_code, "error": "duplicate case_code in batch"})
            continue
        seen.add(case_code)
        if await session.scalar(select(EvalCase.id).where(EvalCase.case_code == case_code)) is not None:
            skipped.append({"index": index, "case_code": case_code})
            continue
        try:
            async with session.begin_nested():
                case = await case_service.create_case(session, case_code=case_code,
                                                      case_name=item["case_name"], category=item["category"])
                version = await case_service.create_version(
                    session, case.id, input_data=item["input_data"], source=source,
                    approval_status="PENDING", created_by=created_by,
                    product_snapshot_id=item["product_snapshot_id"],
                    **{field: item.get(field) for field in _FIELDS})
                for tag in item["tags"]:
                    session.add(EvalCaseTag(case_id=case.id, tag=tag))
                await session.flush()
        except IntegrityError:
            failed.append({"index": index, "case_code": case_code, "error": "case_code already exists"})
            continue
        created.append({"index": index, "case_code": case_code, "case_id": case.id,
                        "case_version_id": version.id})
    return {"created": created, "skipped": skipped, "failed": failed}


async def create_candidate_case_from_run(session: AsyncSession, agent_run_id: int, *,
                                         case_code: str | None = None, case_name: str | None = None,
                                         category: str = "CONTENT_QUALITY") -> tuple[EvalCase, EvalCaseVersion]:
    run = await session.get(AgentRun, agent_run_id)
    if run is None:
        raise AgentRunNotFoundError(f"agent run {agent_run_id} not found")
    if not run.input_data:
        raise CaseImportError(f"agent run {agent_run_id} has no input_data")
    code = case_code or f"CAND-{run.id}-{uuid.uuid4().hex[:6]}"
    if await session.scalar(select(EvalCase.id).where(EvalCase.case_code == code)) is not None:
        raise CandidateCaseExistsError(f"case_code {code} already exists")
    case = await case_service.create_case(session, case_code=code,
                                          case_name=case_name or f"线上候选 {run.run_code}", category=category)
    version = await case_service.create_version(
        session, case.id, input_data=run.input_data,
        expected_behavior={"output_data": run.output_data} if run.output_data else None,
        product_snapshot_id=run.product_snapshot_id, source="GENERATED", approval_status="PENDING")
    return case, version
```

- [ ] **Step 4: 验证通过**

Run: `.\.venv\Scripts\python.exe -m pytest tests/test_case_import.py -q` → 1 passed。

- [ ] **Step 5: 提交**

```bash
git add app/services/case_import_service.py tests/test_case_import.py
git commit -m "feat: add case bulk import and run-derived candidate service"
```

---

### Task 3: 导入/审核/过滤/候选 API

**Files:**
- Modify: `app/schemas/case.py`、`app/api/cases.py`、`app/services/case_service.py`、`app/main.py`
- Create: `app/api/run_cases.py`、`tests/test_case_api_flow.py`

**Interfaces:**
- Consumes: `case_import_service.import_cases`、`create_candidate_case_from_run`（Task 2）。
- Produces: `CaseImportRequest(cases: list[dict], 1..200)`、`CaseImportResult(created/skipped/failed: list[dict])`、`CaseVersionApprovalUpdate`、`CandidateCaseCreate`、`CandidateCaseRead(case, case_version)`。
- Produces: `set_approval_status(session, case_version_id, approval_status) -> EvalCaseVersion`、`ApprovalTransitionError(CaseServiceError)`；`list_cases(..., approval_status=None)`。
- Produces: `POST /cases/import`、`PATCH /case-versions/{id}/approval`、`GET /cases?approval_status=`、`POST /runs/{agent_run_id}/candidate-case`。

- [ ] **Step 1: 写失败测试**

```python
# tests/test_case_api_flow.py
import uuid

from httpx import ASGITransport, AsyncClient
from sqlalchemy import text

from app.core.database import AsyncSessionLocal
from app.main import app
from app.models import AgentRun


async def test_import_approve_filter_and_candidate() -> None:
    suffix = uuid.uuid4().hex[:8]
    code = f"IMPORT-API-{suffix}"
    item = {"case_code": code, "case_name": "接口导入", "category": "CONTENT_QUALITY",
            "input_data": {"channel": "APP"}}
    async with AsyncSessionLocal() as s:
        run = AgentRun(run_code=f"CAND-RUN-{suffix}", run_mode="PRODUCTION", status="SUCCESS",
                       input_data={"channel": "WeChat"})
        s.add(run)
        await s.commit()
        run_id = run.id
    try:
        async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
            resp = await client.post("/cases/import", json={"cases": [item, item]})
            body = resp.json()
            assert (resp.status_code, [i["case_code"] for i in body["created"]]) == (200, [code])
            assert body["failed"][0]["index"] == 1
            version_id = body["created"][0]["case_version_id"]
            resp = await client.get("/cases", params={"approval_status": "PENDING", "limit": 200})
            assert any(i["case_code"] == code for i in resp.json())
            resp = await client.patch(f"/case-versions/{version_id}/approval", json={"approval_status": "APPROVED"})
            assert (resp.status_code, resp.json()["approval_status"]) == (200, "APPROVED")
            assert (await client.patch(f"/case-versions/{version_id}/approval",
                                       json={"approval_status": "REJECTED"})).status_code == 409
            assert (await client.patch(f"/case-versions/{version_id}/approval",
                                       json={"approval_status": "DONE"})).status_code == 422
            assert (await client.post("/cases/import", json={"cases": [
                {**item, "case_code": f"IMPORT-L-{i}"} for i in range(201)]})).status_code == 422
            resp = await client.post(f"/runs/{run_id}/candidate-case",
                                     json={"case_code": f"CAND-API-{suffix}", "case_name": "线上候选"})
            candidate = resp.json()["case_version"]
            assert (resp.status_code, candidate["source"], candidate["approval_status"]) == (201, "GENERATED", "PENDING")
            assert candidate["input_data"] == {"channel": "WeChat"}
            assert (await client.post("/runs/99999999/candidate-case", json={})).status_code == 404
    finally:
        async with AsyncSessionLocal() as s:
            await s.execute(text("delete from agent_run where run_code like 'CAND-RUN-%'"))
            await s.execute(text("delete from eval_case where case_code like 'IMPORT-%'"))
            await s.execute(text("delete from eval_case where case_code like 'CAND-%'"))
            await s.commit()
```

- [ ] **Step 2: 确认失败**

Run: `.\.venv\Scripts\python.exe -m pytest tests/test_case_api_flow.py -q` → FAIL：`POST /cases/import` 与 `PATCH /case-versions/...` 返回 404。

- [ ] **Step 3: 完整实现**

`app/schemas/case.py` 追加（文件头补 `from typing import Literal`）：

```python
class CaseImportRequest(BaseModel):
    cases: list[dict] = Field(min_length=1, max_length=200)


class CaseImportResult(BaseModel):
    created: list[dict]
    skipped: list[dict]
    failed: list[dict]


class CaseVersionApprovalUpdate(BaseModel):
    approval_status: Literal["APPROVED", "REJECTED"]


class CandidateCaseCreate(BaseModel):
    case_code: str | None = Field(default=None, min_length=1, max_length=64)
    case_name: str | None = Field(default=None, min_length=1, max_length=128)
    category: str = Field(default="CONTENT_QUALITY", min_length=1, max_length=64)


class CandidateCaseRead(BaseModel):
    case: CaseRead
    case_version: CaseVersionRead
```

`app/services/case_service.py`：新增 `ApprovalTransitionError` 与 `set_approval_status`，并给 `list_cases` 加 `approval_status` 参数与过滤：

```python
class ApprovalTransitionError(CaseServiceError): pass


async def set_approval_status(session: AsyncSession, case_version_id: int,
                              approval_status: str) -> EvalCaseVersion:
    version = await session.get(EvalCaseVersion, case_version_id)
    if version is None:
        raise CaseNotFoundError(f"case version {case_version_id} not found")
    if version.approval_status != "PENDING":
        raise ApprovalTransitionError(
            f"case version {case_version_id} is {version.approval_status}, only PENDING can be reviewed")
    version.approval_status = approval_status
    await session.flush()
    return version


# list_cases 内，status 过滤之后：
    if approval_status is not None:
        statement = statement.where(select(EvalCaseVersion.id).where(
            EvalCaseVersion.case_id == EvalCase.id,
            EvalCaseVersion.approval_status == approval_status).exists())
```

`app/api/cases.py`：`_to_http_error` 在 `CaseServiceError` 分支前加 `ApprovalTransitionError → 409`；`list_cases` 增加 `approval_status: str | None = None` 并透传；追加：

```python
version_router = APIRouter(prefix="/case-versions", tags=["Cases"])


@router.post("/import", response_model=CaseImportResult)
async def import_cases(payload: CaseImportRequest, db: AsyncSession = Depends(get_db)):
    result = await case_import_service.import_cases(db, payload.cases, created_by="api")
    await db.commit()
    return result


@version_router.patch("/{case_version_id}/approval", response_model=CaseVersionRead)
async def approve_case_version(case_version_id: int, payload: CaseVersionApprovalUpdate,
                               db: AsyncSession = Depends(get_db)):
    try:
        version = await case_service.set_approval_status(db, case_version_id, payload.approval_status)
        await db.commit()
    except CaseServiceError as exc:
        await db.rollback()
        raise _to_http_error(exc)
    return version
```

`app/api/run_cases.py`：

```python
"""线上运行沉淀候选用例：把真实运行转成待审核用例版本。"""

from fastapi import APIRouter, Depends, HTTPException
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.database import get_db
from app.schemas.case import CandidateCaseCreate, CandidateCaseRead
from app.services import case_import_service
from app.services.case_import_service import AgentRunNotFoundError, CandidateCaseExistsError, CaseImportError

router = APIRouter(prefix="/runs", tags=["Runs"])


@router.post("/{agent_run_id}/candidate-case", response_model=CandidateCaseRead, status_code=201)
async def create_candidate_case(agent_run_id: int, payload: CandidateCaseCreate,
                                db: AsyncSession = Depends(get_db)):
    try:
        case, case_version = await case_import_service.create_candidate_case_from_run(
            db, agent_run_id, case_code=payload.case_code,
            case_name=payload.case_name, category=payload.category)
        await db.commit()
    except CaseImportError as exc:
        await db.rollback()
        status = 404 if isinstance(exc, AgentRunNotFoundError) else (
            409 if isinstance(exc, CandidateCaseExistsError) else 400)
        raise HTTPException(status_code=status, detail=str(exc))
    return CandidateCaseRead(case=case, case_version=case_version)
```

`app/main.py`：从 `app.api.cases` 同时导入 `version_router`，导入 `app.api.run_cases.router`，在 `include_router(case_router)` 后注册两者。

- [ ] **Step 4: 验证通过**

Run: `.\.venv\Scripts\python.exe -m pytest tests/test_case_api_flow.py -q` → 1 passed。

- [ ] **Step 5: 提交**

```bash
git add app/schemas/case.py app/api/cases.py app/api/run_cases.py app/services/case_service.py app/main.py tests/test_case_api_flow.py
git commit -m "feat: expose case import, approval and candidate APIs"
```

---

### Task 4: CLI 导入与审核

**Files:**
- Modify: `app/cli.py`（`build_parser`、新增两个处理函数、`async_main` 分派）
- Create: `tests/test_case_cli.py`

**Interfaces:**
- Consumes: `case_import_service.import_cases`、`case_service.set_approval_status`、`CaseNotFoundError`、`ApprovalTransitionError`。
- Produces: `import-cases --file PATH [--json]`、`approve-case --case-version-id N --status APPROVED|REJECTED`；整批失败退出 1。

- [ ] **Step 1: 写失败测试**

```python
# tests/test_case_cli.py
import json
import uuid
from pathlib import Path

from sqlalchemy import text

from app.cli import EXIT_ERROR, EXIT_PASSED, async_main
from app.core.database import AsyncSessionLocal
from app.services import case_import_service


async def test_import_and_approve_cli(tmp_path, capsys) -> None:
    code = f"IMPORT-CLI-{uuid.uuid4().hex[:8]}"
    ok_file, bad_file = Path(tmp_path) / "ok.json", Path(tmp_path) / "bad.json"
    ok_file.write_text(json.dumps({"cases": [{"case_code": code, "case_name": "CLI 导入",
                         "category": "CONTENT_QUALITY", "input_data": {"channel": "SMS"}}]}), encoding="utf-8")
    bad_file.write_text(json.dumps([{"case_code": "IMPORT-CLI-BAD"}]), encoding="utf-8")
    try:
        assert await async_main(["import-cases", "--file", str(ok_file), "--json"]) == EXIT_PASSED
        payload = json.loads(capsys.readouterr().out.strip())
        assert payload["created"][0]["case_code"] == code and payload["failed"] == []
        assert await async_main(["import-cases", "--file", str(bad_file)]) == EXIT_ERROR
        async with AsyncSessionLocal() as s:
            result = await case_import_service.import_cases(
                s, [{"case_code": f"{code}-A", "case_name": "CLI 审核",
                     "category": "CONTENT_QUALITY", "input_data": {"channel": "SMS"}}])
            await s.commit()
        version_id = result["created"][0]["case_version_id"]
        assert await async_main(
            ["approve-case", "--case-version-id", str(version_id), "--status", "APPROVED"]) == EXIT_PASSED
        assert "status=APPROVED" in capsys.readouterr().out
        assert await async_main(
            ["approve-case", "--case-version-id", str(version_id), "--status", "REJECTED"]) == EXIT_ERROR
        async with AsyncSessionLocal() as s:
            assert await s.scalar(text("select approval_status from eval_case_version where id = :i"),
                                  {"i": version_id}) == "APPROVED"
    finally:
        async with AsyncSessionLocal() as s:
            await s.execute(text("delete from eval_case where case_code like 'IMPORT-%'"))
            await s.commit()
```

- [ ] **Step 2: 确认失败**

Run: `.\.venv\Scripts\python.exe -m pytest tests/test_case_cli.py -q` → FAIL：argparse 报 `invalid choice: 'import-cases'`。

- [ ] **Step 3: 完整实现**

`build_parser` 内追加：

```python
    import_cases = sub.add_parser("import-cases", help="从 JSON 文件批量导入用例")
    import_cases.add_argument("--file", required=True, help='JSON 数组或 {"cases": [...]}')
    import_cases.add_argument("--json", action="store_true", help="只输出 JSON 结论")

    approve = sub.add_parser("approve-case", help="审核单个用例版本")
    approve.add_argument("--case-version-id", type=int, required=True)
    approve.add_argument("--status", required=True, choices=["APPROVED", "REJECTED"])
```

模块级处理函数：

```python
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


async def run_approve_case(args) -> int:
    from app.services import case_service

    async with AsyncSessionLocal() as session:
        try:
            version = await case_service.set_approval_status(session, args.case_version_id, args.status)
            await session.commit()
        except (case_service.CaseNotFoundError, case_service.ApprovalTransitionError) as exc:
            await session.rollback()
            print(f"[approve-case] {exc}", file=sys.stderr)
            return EXIT_ERROR
    print(f"[approve-case] case_version={version.id} status={version.approval_status}")
    return EXIT_PASSED
```

`async_main` 的 `try` 内追加：

```python
        if args.command == "import-cases":
            return await run_import_cases(args)
        if args.command == "approve-case":
            return await run_approve_case(args)
```

- [ ] **Step 4: 验证通过**

Run: `.\.venv\Scripts\python.exe -m pytest tests/test_case_cli.py -q` → 1 passed。

- [ ] **Step 5: 全量回归并提交**

Run: `.\.venv\Scripts\python.exe -m pytest -q` → 100 passed（96 + 4 条新增）。

```bash
git add app/cli.py tests/test_case_cli.py
git commit -m "feat: add case import and approval CLI commands"
```
