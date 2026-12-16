import uuid

import pytest
from sqlalchemy import text

from app.core.database import AsyncSessionLocal
from app.models import AgentRun
from app.services import case_import_service, case_service, dataset_service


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


async def test_approval_records_reviewer_and_time() -> None:
    try:
        async with AsyncSessionLocal() as s:
            case = await case_service.create_case(
                s, case_code=f"APPROVE-AUDIT-{uuid.uuid4().hex[:8]}",
                case_name="审核留痕", category="CONTENT_QUALITY")
            approved_version = await case_service.create_version(
                s, case.id, input_data={"channel": "SMS"}, approval_status="PENDING")
            rejected_version = await case_service.create_version(
                s, case.id, input_data={"channel": "APP"}, approval_status="PENDING")
            await s.commit()

            approved_version = await case_service.set_approval_status(
                s, approved_version.id, "APPROVED", approved_by="reviewer-a")
            rejected_version = await case_service.set_approval_status(
                s, rejected_version.id, "REJECTED", approved_by="reviewer-b")
            await s.commit()

            assert approved_version.approved_by == "reviewer-a"
            assert approved_version.approved_at is not None
            assert rejected_version.approved_by == "reviewer-b"
            assert rejected_version.approved_at is not None
    finally:
        async with AsyncSessionLocal() as s:
            await s.execute(text("delete from eval_case where case_code like 'APPROVE-AUDIT-%'"))
            await s.commit()


async def test_regression_link_unique_index_and_candidate_code() -> None:
    suffix = uuid.uuid4().hex[:8]
    run_code = f"CAND-RUN-{suffix}"
    candidate_code: str | None = None
    try:
        async with AsyncSessionLocal() as s:
            indexdef = await s.scalar(text(
                "select indexdef from pg_indexes"
                " where indexname = 'uq_eval_issue_case_regression_issue'"))
            assert indexdef is not None and "UNIQUE" in indexdef
            assert "REGRESSION_CASE" in indexdef

            run = AgentRun(run_code=run_code, run_mode="PRODUCTION", status="SUCCESS",
                           input_data={"channel": "WeChat"})
            s.add(run)
            await s.commit()

            case, version = await case_import_service.create_candidate_case_from_run(s, run.id)
            candidate_code = case.case_code
            await s.commit()
            assert candidate_code == f"CAND-{run.id}"
            assert version.approval_status == "PENDING"

            with pytest.raises(case_import_service.CandidateCaseExistsError):
                await case_import_service.create_candidate_case_from_run(s, run.id)
    finally:
        async with AsyncSessionLocal() as s:
            if candidate_code:
                await s.execute(text("delete from eval_case where case_code = :code"),
                                {"code": candidate_code})
            await s.execute(text("delete from agent_run where run_code like 'CAND-RUN-%'"))
            await s.commit()
