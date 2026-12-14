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
