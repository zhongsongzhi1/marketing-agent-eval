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
