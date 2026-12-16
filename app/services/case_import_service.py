"""用例批量导入与线上运行沉淀：逐条独立处理，单条失败不影响整批。"""

from sqlalchemy import select
from sqlalchemy.exc import DataError, IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession

from app.models import AgentRun, EvalCase, EvalCaseTag, EvalCaseVersion
from app.services import case_service

_FIELDS = (
    "business_context",
    "expected_behavior",
    "expected_params",
    "expected_facts",
    "evaluation_specs",
)


class CaseImportError(ValueError):
    """导入/沉淀的业务异常。"""


class AgentRunNotFoundError(CaseImportError):
    pass


class CandidateCaseExistsError(CaseImportError):
    pass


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
    if not isinstance(tags, list) or not all(
        isinstance(tag, str) and tag.strip() for tag in tags
    ):
        raise CaseImportError("tags must be a list of non-empty strings")
    for field in _FIELDS:
        if payload.get(field) is not None and not isinstance(payload[field], dict):
            raise CaseImportError(f"{field} must be an object")
    return {
        **payload,
        "product_snapshot_id": snapshot_id,
        "tags": list(dict.fromkeys(tag.strip() for tag in tags)),
    }


async def import_cases(
    session: AsyncSession,
    payloads: list[dict],
    *,
    source: str = "IMPORTED",
    created_by: str | None = None,
) -> dict:
    created: list[dict] = []
    skipped: list[dict] = []
    failed: list[dict] = []
    seen: set[str] = set()

    for index, payload in enumerate(payloads):
        raw_code = payload.get("case_code") if isinstance(payload, dict) else None
        try:
            item = _parse(payload)
        except CaseImportError as exc:
            failed.append({"index": index, "case_code": raw_code, "error": str(exc)})
            continue

        case_code = item["case_code"]
        if case_code in seen:
            failed.append(
                {
                    "index": index,
                    "case_code": case_code,
                    "error": "duplicate case_code in batch",
                }
            )
            continue
        seen.add(case_code)

        if (
            await session.scalar(
                select(EvalCase.id).where(EvalCase.case_code == case_code)
            )
            is not None
        ):
            skipped.append({"index": index, "case_code": case_code})
            continue

        try:
            async with session.begin_nested():
                case = await case_service.create_case(
                    session,
                    case_code=case_code,
                    case_name=item["case_name"],
                    category=item["category"],
                )
                version = await case_service.create_version(
                    session,
                    case.id,
                    input_data=item["input_data"],
                    source=source,
                    approval_status="PENDING",
                    created_by=created_by,
                    product_snapshot_id=item["product_snapshot_id"],
                    **{field: item.get(field) for field in _FIELDS},
                )
                for tag in item["tags"]:
                    session.add(EvalCaseTag(case_id=case.id, tag=tag))
                await session.flush()
        except IntegrityError as exc:
            detail = str(exc.orig)
            failed.append(
                {
                    "index": index,
                    "case_code": case_code,
                    "error": (
                        "case_code already exists"
                        if "case_code" in detail
                        else f"database constraint violation: {exc.orig}"
                    ),
                }
            )
            continue
        except DataError as exc:
            failed.append(
                {
                    "index": index,
                    "case_code": case_code,
                    "error": f"invalid field value: {exc.orig}",
                }
            )
            continue

        created.append(
            {
                "index": index,
                "case_code": case_code,
                "case_id": case.id,
                "case_version_id": version.id,
            }
        )

    return {"created": created, "skipped": skipped, "failed": failed}


async def create_candidate_case_from_run(
    session: AsyncSession,
    agent_run_id: int,
    *,
    case_code: str | None = None,
    case_name: str | None = None,
    category: str = "CONTENT_QUALITY",
) -> tuple[EvalCase, EvalCaseVersion]:
    run = await session.get(AgentRun, agent_run_id)
    if run is None:
        raise AgentRunNotFoundError(f"agent run {agent_run_id} not found")
    if not run.input_data:
        raise CaseImportError(f"agent run {agent_run_id} has no input_data")

    # 同一运行只沉淀一个候选用例，确定性编码保证并发/重复调用不会产生副本
    code = case_code or f"CAND-{run.id}"
    if (
        await session.scalar(select(EvalCase.id).where(EvalCase.case_code == code))
        is not None
    ):
        raise CandidateCaseExistsError(f"case_code {code} already exists")

    try:
        async with session.begin_nested():
            case = await case_service.create_case(
                session,
                case_code=code,
                case_name=case_name or f"线上候选 {run.run_code}",
                category=category,
            )
            version = await case_service.create_version(
                session,
                case.id,
                input_data=run.input_data,
                expected_behavior=(
                    {"output_data": run.output_data} if run.output_data else None
                ),
                product_snapshot_id=run.product_snapshot_id,
                source="GENERATED",
                approval_status="PENDING",
            )
    except IntegrityError as exc:
        raise CandidateCaseExistsError(f"case_code {code} already exists") from exc
    return case, version
