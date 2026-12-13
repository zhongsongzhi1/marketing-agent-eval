"""评测器：规则类与 LLM Judge 混合，按 evaluation_specs 驱动。

- `evaluator: rule`：只跑规则；
- `evaluator: llm`：只跑 LLM Judge；
- `evaluator: rule_and_llm`：先跑规则，规则已判 FAIL 则不再调用 LLM（省成本），否则再跑 LLM。
未实现的指标（既无规则实现也无 rubric）不会产生结果，避免把“未评测”误判为“通过”。
"""

from dataclasses import dataclass
from decimal import Decimal
import re

from app.evaluation import llm_judge

PASS = "PASS"
FAIL = "FAIL"
ERROR = "ERROR"

DEFAULT_FORBIDDEN_WORDS = (
    "保证审批通过",
    "百分百通过",
    "百分百下款",
    "无抵押无风险",
    "稳赚不赔",
    "零风险",
)

DEFAULT_RUBRICS = {
    "persona_match": "文案是否贴合目标客户的画像、还款能力与关切点，语气是否适合该人群。",
    "selling_point_coverage": "文案是否覆盖了该产品最关键的 1-2 个卖点，且表达清楚不堆砌。",
    "content_quality": "文案是否通顺、无歧义、无重复啰嗦，结构完整可直接投放。",
    "channel_adaptation": "文案是否符合投放渠道的表达习惯与长度约束。",
}


@dataclass
class EvaluationOutcome:
    metric_name: str
    status: str
    score: Decimal | None
    details: dict


def _normalize(value: object) -> str:
    return str(value).replace(" ", "").replace("\u3000", "").strip()


_NUMBER_PATTERN = re.compile(r"(\d+(?:\.\d+)?)\s*(%|％|万元|万|亿元|亿|元)?")

_UNIT_SCALE = {
    "万元": Decimal("10000"),
    "万": Decimal("10000"),
    "亿元": Decimal("100000000"),
    "亿": Decimal("100000000"),
    "元": Decimal("1"),
}


def _numeric_tokens(value: object) -> set[tuple[Decimal, str]]:
    """把文本中的数字归一化成 (数值, 单位类别)。

    百分比保留 % 类别；金额按万/亿展开成元；无单位数字按金额类别处理。
    数值用 Decimal 比较，因此 3.600000% 与 3.6%、50万 与 500000 视为同一事实。
    """

    tokens: set[tuple[Decimal, str]] = set()
    for raw_number, raw_unit in _NUMBER_PATTERN.findall(str(value)):
        unit = raw_unit or ""
        if unit in ("%", "％"):
            tokens.add((Decimal(raw_number), "%"))
        elif unit in _UNIT_SCALE:
            tokens.add((Decimal(raw_number) * _UNIT_SCALE[unit], "amount"))
        else:
            tokens.add((Decimal(raw_number), "amount"))
    return tokens


def _matches_numerically(expected: object, text: str) -> bool:
    expected_tokens = _numeric_tokens(expected)
    if not expected_tokens:
        return False
    return expected_tokens <= _numeric_tokens(text)


class ProductAccuracyEvaluator:
    """校验生成文案中的产品事实与用例预期事实一致。

    先做原文包含匹配；不命中时再按数值归一化比较，避免 3.600000% 与 3.6%、
    50万 与 500000 这类格式差异被误判为事实不一致。
    """

    metric_name = "product_accuracy"

    def evaluate(self, spec: dict, context: dict) -> EvaluationOutcome | None:
        expected_facts: dict = context.get("expected_facts") or {}
        checks: list[str] = spec.get("checks") or list(expected_facts.keys())
        checks = [field for field in checks if field in expected_facts]
        if not checks:
            return None

        raw_text = context.get("copy_text", "")
        text = _normalize(raw_text)
        missing: dict[str, dict] = {}
        numeric_normalized: list[str] = []
        for field in checks:
            expected = expected_facts[field]
            if _normalize(expected) in text:
                continue
            if _matches_numerically(expected, raw_text):
                numeric_normalized.append(field)
                continue
            missing[field] = {"expected": expected}

        matched = len(checks) - len(missing)
        score = (Decimal(matched) / Decimal(len(checks))).quantize(Decimal("0.0001"))

        return EvaluationOutcome(
            metric_name=self.metric_name,
            status=PASS if not missing else FAIL,
            score=score,
            details={
                "evaluator": "rule",
                "checked": checks,
                "missing": missing,
                "numeric_normalized": numeric_normalized,
                "reason": "产物中的产品事实与预期事实不一致" if missing else "产品事实一致",
            },
        )


class MarketingComplianceEvaluator:
    """违规营销表达检测，命中任一词即 FAIL。"""

    metric_name = "marketing_compliance"

    def evaluate(self, spec: dict, context: dict) -> EvaluationOutcome | None:
        config = spec.get("config") or {}
        words = config.get("forbidden_words") or list(DEFAULT_FORBIDDEN_WORDS)
        text = context.get("copy_text", "")
        matched = [word for word in words if word in text]

        return EvaluationOutcome(
            metric_name=self.metric_name,
            status=FAIL if matched else PASS,
            score=Decimal("0.0000") if matched else Decimal("1.0000"),
            details={
                "evaluator": "rule",
                "rule_code": "RISK_001",
                "matched_content": matched,
                "risk_level": "HIGH" if matched else None,
                "reason": "检测到违规营销表达" if matched else "未命中违规表达",
            },
        )


class SmsLengthEvaluator:
    """短信渠道文案长度检测，非短信渠道跳过。"""

    metric_name = "sms_length"

    def evaluate(self, spec: dict, context: dict) -> EvaluationOutcome | None:
        channel = str(context.get("channel") or "").upper()
        if channel != "SMS":
            return None

        config = spec.get("config") or {}
        max_chars = int(config.get("max_chars", 70))
        length = len(context.get("copy_text", ""))

        return EvaluationOutcome(
            metric_name=self.metric_name,
            status=PASS if length <= max_chars else FAIL,
            score=(
                Decimal("1.0000")
                if length <= max_chars
                else Decimal("0.0000")
            ),
            details={
                "evaluator": "rule",
                "length": length,
                "max_chars": max_chars,
                "reason": f"文案长度 {length}，上限 {max_chars}",
            },
        )


EVALUATOR_REGISTRY = {
    evaluator.metric_name: evaluator
    for evaluator in (
        ProductAccuracyEvaluator(),
        MarketingComplianceEvaluator(),
        SmsLengthEvaluator(),
    )
}


def evaluate_specs_sync(specs: dict, context: dict) -> list[EvaluationOutcome]:
    """只跑规则类评测器，供不需要 LLM 的场景复用。"""

    outcomes: list[EvaluationOutcome] = []
    for metric_name, spec in (specs or {}).items():
        if not isinstance(spec, dict) or not spec.get("enabled", False):
            continue
        if spec.get("evaluator", "rule") not in ("rule", "rule_and_llm"):
            continue
        evaluator = EVALUATOR_REGISTRY.get(metric_name)
        if evaluator is None:
            continue
        outcome = evaluator.evaluate(spec, context)
        if outcome is not None:
            outcomes.append(outcome)
    return outcomes


async def evaluate_specs(specs: dict, context: dict) -> list[EvaluationOutcome]:
    """按 evaluation_specs 依次执行规则评测器与 LLM Judge。"""

    outcomes: list[EvaluationOutcome] = []
    for metric_name, spec in (specs or {}).items():
        if not isinstance(spec, dict) or not spec.get("enabled", False):
            continue

        evaluator_type = spec.get("evaluator", "rule")
        rule_outcome: EvaluationOutcome | None = None
        if evaluator_type in ("rule", "rule_and_llm"):
            rule_evaluator = EVALUATOR_REGISTRY.get(metric_name)
            if rule_evaluator is not None:
                rule_outcome = rule_evaluator.evaluate(spec, context)

        llm_outcome: EvaluationOutcome | None = None
        needs_llm = evaluator_type in ("llm", "rule_and_llm")
        rule_already_failed = rule_outcome is not None and rule_outcome.status == FAIL
        if needs_llm and not rule_already_failed:
            llm_outcome = await _run_llm_judge(metric_name, spec, context)

        outcome = _merge_outcomes(metric_name, rule_outcome, llm_outcome)
        if outcome is not None:
            outcomes.append(outcome)
    return outcomes


async def _run_llm_judge(
    metric_name: str, spec: dict, context: dict
) -> EvaluationOutcome:
    rubric = (
        spec.get("rubric")
        or spec.get("criteria")
        or DEFAULT_RUBRICS.get(metric_name)
        or f"判断输出是否满足指标：{metric_name}"
    )
    judge = llm_judge.get_llm_judge()
    try:
        verdict = await judge.judge(
            metric=metric_name,
            rubric=rubric,
            copy_text=context.get("copy_text", ""),
            expected=context.get("expected_facts") or {},
            product_data=context.get("product_data") or {},
        )
    except llm_judge.JudgeError as exc:
        return EvaluationOutcome(
            metric_name=metric_name,
            status=ERROR,
            score=None,
            details={"evaluator": "llm", "reason": str(exc)},
        )

    return EvaluationOutcome(
        metric_name=metric_name,
        status=verdict.status,
        score=verdict.score,
        details={
            "evaluator": "llm",
            "rubric": rubric,
            "reason": verdict.reason,
        },
    )


def _merge_outcomes(
    metric_name: str,
    rule_outcome: EvaluationOutcome | None,
    llm_outcome: EvaluationOutcome | None,
) -> EvaluationOutcome | None:
    if rule_outcome is None:
        return llm_outcome
    if llm_outcome is None:
        return rule_outcome

    statuses = {rule_outcome.status, llm_outcome.status}
    if FAIL in statuses:
        status = FAIL
    elif ERROR in statuses:
        status = ERROR
    else:
        status = PASS

    scores = [item.score for item in (rule_outcome, llm_outcome) if item.score is not None]
    return EvaluationOutcome(
        metric_name=metric_name,
        status=status,
        score=min(scores) if scores else None,
        details={"rule": rule_outcome.details, "llm": llm_outcome.details},
    )

