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
