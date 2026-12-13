import uuid
from decimal import Decimal

import pytest
from httpx import ASGITransport, AsyncClient
from sqlalchemy import text

from app.core.database import AsyncSessionLocal
from app.main import app
from app.models import EvalCase, EvalCaseVersion, EvalResult
from app.services import dataset_service, task_service


@pytest.fixture
async def client():
    transport = ASGITransport(app=app)
    async with AsyncClient(transport=transport, base_url="http://test") as async_client:
        yield async_client
    async with AsyncSessionLocal() as session:
        await session.execute(
            text(
                "delete from eval_result where case_run_id in ("
                " select id from eval_case_run where task_id in ("
                "  select id from eval_task where task_code like 'TREND-%'))"
            )
        )
        await session.execute(text("delete from eval_task where task_code like 'TREND-%'"))
        await session.execute(
            text("delete from eval_dataset where dataset_code like 'TREND-%'")
        )
        await session.execute(
            text("delete from eval_case where case_code like 'TREND-%'")
        )
        await session.commit()


async def _make_dataset(suffix: str, case_count: int = 2) -> int:
    async with AsyncSessionLocal() as session:
        dataset = await dataset_service.create_dataset(
            session, dataset_code=f"TREND-DS-{suffix}", dataset_name="趋势数据集"
        )
        version = await dataset_service.create_version(session, dataset.id, version="V1")
        for index in range(case_count):
            case = EvalCase(
                case_code=f"TREND-CASE-{suffix}-{index}",
                case_name=f"用例{index}",
                category="PRODUCT_ACCURACY",
            )
            session.add(case)
            await session.flush()
            case_version = EvalCaseVersion(
                case_id=case.id, version=1, input_data={"index": index}
            )
            session.add(case_version)
            await session.flush()
            await dataset_service.add_case(session, version.id, case_version.id)
        await dataset_service.publish(session, version.id)
        await session.commit()
        return version.id


async def _make_task(
    suffix: str, dataset_version_id: int, plan: list[dict[str, str]], tag: str
) -> int:
    async with AsyncSessionLocal() as session:
        task = await task_service.create_task(
            session,
            task_code=f"TREND-TASK-{suffix}-{tag}",
            task_name=tag,
            evaluation_mode="REGRESSION",
            dataset_version_ids=[dataset_version_id],
            config_snapshot={"agent": {"version": tag}},
            evaluator_version="E1",
        )
        await task_service.start_task(session, task.id)
        runs = await task_service.list_case_runs(session, task.id)
        for run, metrics in zip(runs, plan):
            run.run_status = "SUCCESS"
            for metric_name, status in metrics.items():
                session.add(
                    EvalResult(
                        case_run_id=run.id,
                        evaluator_name="rule",
                        evaluator_type="RULE",
                        metric_name=metric_name,
                        evaluator_version="E1",
                        status=status,
                        score=Decimal("1.0000") if status == "PASS" else Decimal("0.0000"),
                    )
                )
        await session.commit()
        await task_service.complete_task(session, task.id)
        await session.commit()
        return task.id


async def test_compare_detects_regression(client):
    suffix = uuid.uuid4().hex[:6]
    version_id = await _make_dataset(suffix)
    all_pass = {"product_accuracy": "PASS", "marketing_compliance": "PASS"}
    baseline_id = await _make_task(suffix, version_id, [all_pass, all_pass], "base")
    current_id = await _make_task(
        suffix,
        version_id,
        [all_pass, {"product_accuracy": "PASS", "marketing_compliance": "FAIL"}],
        "cur",
    )

    resp = await client.get(
        "/trends/compare",
        params={"current_task_id": current_id, "baseline_task_id": baseline_id},
    )
    assert resp.status_code == 200
    data = resp.json()

    assert data["verdict"] == "REGRESSED"
    assert data["baseline"]["task_id"] == baseline_id
    assert len(data["new_failures"]) == 1
    assert data["new_failures"][0]["failures"] == ["marketing_compliance"]
    assert data["fixed"] == []

    compliance = next(
        item for item in data["metrics"] if item["metric_name"] == "marketing_compliance"
    )
    assert float(compliance["baseline_pass_rate"]) == 1.0
    assert float(compliance["current_pass_rate"]) == 0.5
    assert float(compliance["delta"]) == -0.5


async def test_auto_baseline_and_improvement(client):
    suffix = uuid.uuid4().hex[:6]
    version_id = await _make_dataset(suffix)
    all_pass = {"product_accuracy": "PASS", "marketing_compliance": "PASS"}
    broken = {"product_accuracy": "FAIL", "marketing_compliance": "PASS"}

    baseline_id = await _make_task(suffix, version_id, [broken, all_pass], "old")
    current_id = await _make_task(suffix, version_id, [all_pass, all_pass], "new")

    resp = await client.get("/trends/compare", params={"current_task_id": current_id})
    assert resp.status_code == 200
    data = resp.json()

    assert data["baseline"]["task_id"] == baseline_id
    assert data["verdict"] == "IMPROVED"
    assert len(data["fixed"]) == 1
    assert data["fixed"][0]["previous_failures"] == ["product_accuracy"]
    accuracy = next(
        item for item in data["metrics"] if item["metric_name"] == "product_accuracy"
    )
    assert float(accuracy["delta"]) == 0.5


async def test_compare_reports_missing_task(client):
    resp = await client.get("/trends/compare", params={"current_task_id": 99999999})
    assert resp.status_code == 404


async def test_compare_rejects_running_task(client):
    suffix = uuid.uuid4().hex[:6]
    version_id = await _make_dataset(suffix, case_count=1)
    async with AsyncSessionLocal() as session:
        task = await task_service.create_task(
            session,
            task_code=f"TREND-TASK-{suffix}-run",
            task_name="running",
            evaluation_mode="REGRESSION",
            dataset_version_ids=[version_id],
            config_snapshot={"agent": {"version": "V1"}},
            evaluator_version="E1",
        )
        await task_service.start_task(session, task.id)
        await session.commit()
        task_id = task.id

    resp = await client.get("/trends/compare", params={"current_task_id": task_id})
    assert resp.status_code == 409
