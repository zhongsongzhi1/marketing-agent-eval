"""测试用例与用例版本的服务层规则：用例版本只追加，不覆盖历史内容。"""

from datetime import datetime, timezone

from sqlalchemy import delete, func, or_, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.models import EvalCase, EvalCaseTag, EvalCaseVersion
from app.services.query_utils import like_pattern


class CaseServiceError(ValueError):
    """业务规则错误，API 层据此映射为 4xx。"""


class CaseNotFoundError(CaseServiceError):
    pass


class ApprovalTransitionError(CaseServiceError):
    """只有待审核的用例版本可以流转审核状态。"""


APPROVAL_TARGET_STATUSES = frozenset({"APPROVED", "REJECTED"})


async def create_case(
    session: AsyncSession,
    *,
    case_code: str,
    case_name: str,
    category: str,
) -> EvalCase:
    case = EvalCase(case_code=case_code, case_name=case_name, category=category)
    session.add(case)
    await session.flush()
    return case


async def get_case(session: AsyncSession, case_id: int) -> EvalCase:
    case = await session.get(EvalCase, case_id)
    if case is None:
        raise CaseNotFoundError(f"case {case_id} not found")
    return case


CASE_SORTS = {
    "id_asc": (EvalCase.id.asc(),),
    "id_desc": (EvalCase.id.desc(),),
    "created_at_desc": (EvalCase.created_at.desc(), EvalCase.id.desc()),
    "created_at_asc": (EvalCase.created_at.asc(), EvalCase.id.asc()),
}


def _case_conditions(
    *,
    category: str | None,
    status: str | None,
    approval_status: str | None,
    keyword: str | None,
) -> list:
    conditions = []
    if category is not None:
        conditions.append(EvalCase.category == category)
    if status is not None:
        conditions.append(EvalCase.status == status)
    if approval_status is not None:
        conditions.append(
            select(EvalCaseVersion.id)
            .where(
                EvalCaseVersion.case_id == EvalCase.id,
                EvalCaseVersion.approval_status == approval_status,
            )
            .exists()
        )
    if keyword and keyword.strip():
        pattern = like_pattern(keyword)
        conditions.append(
            or_(
                EvalCase.case_code.ilike(pattern, escape="\\"),
                EvalCase.case_name.ilike(pattern, escape="\\"),
            )
        )
    return conditions


async def list_cases(
    session: AsyncSession,
    *,
    category: str | None = None,
    status: str | None = None,
    approval_status: str | None = None,
    keyword: str | None = None,
    sort: str = "id_asc",
    limit: int = 20,
    offset: int = 0,
) -> list[EvalCase]:
    statement = select(EvalCase).where(
        *_case_conditions(
            category=category,
            status=status,
            approval_status=approval_status,
            keyword=keyword,
        )
    )
    order = CASE_SORTS.get(sort, CASE_SORTS["id_asc"])
    result = await session.execute(
        statement.order_by(*order).limit(limit).offset(offset)
    )
    return list(result.scalars().all())


async def count_cases(
    session: AsyncSession,
    *,
    category: str | None = None,
    status: str | None = None,
    approval_status: str | None = None,
    keyword: str | None = None,
) -> int:
    statement = select(func.count()).select_from(EvalCase).where(
        *_case_conditions(
            category=category,
            status=status,
            approval_status=approval_status,
            keyword=keyword,
        )
    )
    return int(await session.scalar(statement) or 0)


async def update_case(
    session: AsyncSession,
    case_id: int,
    *,
    case_name: str | None = None,
    category: str | None = None,
    status: str | None = None,
) -> EvalCase:
    case = await get_case(session, case_id)
    if case_name is not None:
        case.case_name = case_name
    if category is not None:
        case.category = category
    if status is not None:
        case.status = status
    await session.flush()
    return case


# ---------------------------------------------------------------- 标签


async def add_tag(session: AsyncSession, case_id: int, tag: str) -> EvalCaseTag:
    await get_case(session, case_id)
    case_tag = EvalCaseTag(case_id=case_id, tag=tag)
    session.add(case_tag)
    await session.flush()
    return case_tag


async def list_tags(session: AsyncSession, case_id: int) -> list[EvalCaseTag]:
    await get_case(session, case_id)
    result = await session.execute(
        select(EvalCaseTag).where(EvalCaseTag.case_id == case_id).order_by(EvalCaseTag.tag)
    )
    return list(result.scalars().all())


async def remove_tag(session: AsyncSession, case_id: int, tag: str) -> None:
    await get_case(session, case_id)
    await session.execute(
        delete(EvalCaseTag).where(
            EvalCaseTag.case_id == case_id, EvalCaseTag.tag == tag
        )
    )


# ---------------------------------------------------------------- 用例版本


async def create_version(
    session: AsyncSession,
    case_id: int,
    *,
    version: int | None = None,
    input_data: dict,
    business_context: dict | None = None,
    expected_behavior: dict | None = None,
    expected_params: dict | None = None,
    expected_facts: dict | None = None,
    evaluation_specs: dict | None = None,
    product_snapshot_id: int | None = None,
    source: str = "MANUAL",
    approval_status: str = "APPROVED",
    created_by: str | None = None,
) -> EvalCaseVersion:
    await get_case(session, case_id)

    if version is None:
        max_version = await session.scalar(
            select(func.max(EvalCaseVersion.version)).where(
                EvalCaseVersion.case_id == case_id
            )
        )
        version = 1 if max_version is None else max_version + 1

    case_version = EvalCaseVersion(
        case_id=case_id,
        version=version,
        input_data=input_data,
        business_context=business_context,
        expected_behavior=expected_behavior,
        expected_params=expected_params,
        expected_facts=expected_facts,
        evaluation_specs=evaluation_specs,
        product_snapshot_id=product_snapshot_id,
        source=source,
        approval_status=approval_status,
        created_by=created_by,
    )
    session.add(case_version)
    await session.flush()
    return case_version


async def get_version(
    session: AsyncSession, case_id: int, case_version_id: int
) -> EvalCaseVersion:
    case_version = await session.get(EvalCaseVersion, case_version_id)
    if case_version is None or case_version.case_id != case_id:
        raise CaseNotFoundError(
            f"case version {case_version_id} not found in case {case_id}"
        )
    return case_version


async def list_versions(
    session: AsyncSession, case_id: int, *, limit: int = 50, offset: int = 0
) -> list[EvalCaseVersion]:
    await get_case(session, case_id)
    result = await session.execute(
        select(EvalCaseVersion)
        .where(EvalCaseVersion.case_id == case_id)
        .order_by(EvalCaseVersion.version)
        .limit(limit)
        .offset(offset)
    )
    return list(result.scalars().all())


async def set_approval_status(
    session: AsyncSession,
    case_version_id: int,
    approval_status: str,
    *,
    approved_by: str | None = None,
) -> EvalCaseVersion:
    if approval_status not in APPROVAL_TARGET_STATUSES:
        raise ApprovalTransitionError(
            f"unsupported approval status {approval_status!r}, "
            f"only {sorted(APPROVAL_TARGET_STATUSES)} allowed"
        )
    # 行锁串行化并发审核，避免两个审核请求都通过 PENDING 检查
    version = await session.scalar(
        select(EvalCaseVersion)
        .where(EvalCaseVersion.id == case_version_id)
        .with_for_update()
    )
    if version is None:
        raise CaseNotFoundError(f"case version {case_version_id} not found")
    if version.approval_status != "PENDING":
        raise ApprovalTransitionError(
            f"case version {case_version_id} is {version.approval_status}, "
            "only PENDING can be reviewed"
        )
    version.approval_status = approval_status
    version.approved_by = approved_by
    version.approved_at = datetime.now(timezone.utc)
    await session.flush()
    return version
