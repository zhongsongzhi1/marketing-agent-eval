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
                s, [payload, payload, {**payload, "case_code": existing},
                    {"case_code": f"IMPORT-{suffix}-C", "case_name": "缺输入",
                     "category": "CONTENT_QUALITY"}], created_by="tester")
            await s.commit()
            assert [i["case_code"] for i in result["created"]] == [code]
            assert [i["case_code"] for i in result["skipped"]] == [existing]
            assert [i["index"] for i in result["failed"]] == [1, 3]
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


async def test_import_reports_foreign_key_violation_and_keeps_batch() -> None:
    suffix = uuid.uuid4().hex[:6]
    broken, good = f"IMPORT-{suffix}-FK", f"IMPORT-{suffix}-OK"
    base = {"case_name": "外键用例", "category": "CONTENT_QUALITY",
            "input_data": {"channel": "SMS"}}
    try:
        async with AsyncSessionLocal() as s:
            result = await case_import_service.import_cases(
                s, [{**base, "case_code": broken, "product_snapshot_id": 2147483600},
                    {**base, "case_code": good}])
            await s.commit()
            assert [i["case_code"] for i in result["created"]] == [good]
            assert [i["index"] for i in result["failed"]] == [0]
            error = result["failed"][0]["error"]
            assert error.startswith("database constraint violation")
            assert "case_code already exists" != error
    finally:
        async with AsyncSessionLocal() as s:
            await s.execute(text("delete from eval_case where case_code like 'IMPORT-%'"))
            await s.commit()
