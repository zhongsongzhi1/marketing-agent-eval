from app.evaluation.evaluators import FAIL, PASS, ProductAccuracyEvaluator

EVALUATOR = ProductAccuracyEvaluator()

REAL_DRAFT = (
    "💼专注城市白领家装需求，家庭装修贷款为您提供稳健资金支持。"
    "📊装修季专项额度上线，年化利率低至3.600000%，最高额度500000.00。"
    "流程透明规范，预计3个工作日内完成放款。"
)


def _evaluate(copy_text: str, expected_facts: dict, checks: list[str] | None = None):
    spec = {"enabled": True, "evaluator": "rule"}
    if checks is not None:
        spec["checks"] = checks
    return EVALUATOR.evaluate(
        spec,
        {
            "copy_text": copy_text,
            "expected_facts": expected_facts,
            "channel": "WeChat",
        },
    )


def test_rate_with_trailing_zeros_is_not_a_mismatch():
    outcome = _evaluate(REAL_DRAFT, {"interest_rate": "3.6%"})
    assert outcome.status == PASS
    assert outcome.score == 1
    assert outcome.details["numeric_normalized"] == ["interest_rate"]
    assert outcome.details["missing"] == {}


def test_amount_written_in_wan_matches_raw_number():
    outcome = _evaluate("最高额度50万，3天放款", {"max_amount": "500000"})
    assert outcome.status == PASS
    assert outcome.details["numeric_normalized"] == ["max_amount"]


def test_amount_with_cents_still_matches_plain_number():
    outcome = _evaluate("最高额度500000.00元", {"max_amount": "500000"})
    assert outcome.status == PASS


def test_wrong_number_is_still_a_mismatch():
    outcome = _evaluate(REAL_DRAFT, {"interest_rate": "3.8%"})
    assert outcome.status == FAIL
    assert outcome.details["missing"] == {"interest_rate": {"expected": "3.8%"}}
    assert outcome.details["numeric_normalized"] == []


def test_percent_expected_requires_percent_in_text():
    # 预期 3.6%，文案只写了 3.6：单位类别不同，不能算命中
    outcome = _evaluate("年化利率3.6", {"interest_rate": "3.6%"})
    assert outcome.status == FAIL
    assert outcome.details["missing"] == {"interest_rate": {"expected": "3.6%"}}


def test_plain_text_facts_still_match_by_substring():
    outcome = _evaluate("还款方式：等额本息，支持提前还款", {"repayment": "等额本息"})
    assert outcome.status == PASS
    assert outcome.details["numeric_normalized"] == []


def test_partial_match_scores_proportionally():
    outcome = _evaluate(
        REAL_DRAFT,
        {"interest_rate": "3.6%", "repayment": "先息后本"},
        checks=["interest_rate", "repayment"],
    )
    assert outcome.status == FAIL
    assert outcome.score == 0.5
    assert outcome.details["missing"] == {"repayment": {"expected": "先息后本"}}
    assert outcome.details["numeric_normalized"] == ["interest_rate"]
