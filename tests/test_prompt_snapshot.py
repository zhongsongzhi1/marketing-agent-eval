import pytest

from app.services import prompt_snapshot


def test_extract_from_string_and_dict() -> None:
    assert prompt_snapshot.extract_prompt({"prompt": "hello"}) == (
        "hello",
        prompt_snapshot.content_hash("hello"),
    )
    content = "系统提示词"
    digest = prompt_snapshot.content_hash(content)
    assert prompt_snapshot.extract_prompt(
        {"prompt": {"content": content, "hash": digest}}
    ) == (content, digest)
    assert prompt_snapshot.extract_prompt(
        {"prompt": {"text": content}, "prompt_hash": digest}
    ) == (content, digest)


def test_extract_version_only_is_compatible() -> None:
    assert prompt_snapshot.extract_prompt({"prompt": {"version": "P3"}}) == (None, None)
    assert prompt_snapshot.extract_prompt({"prompt_hash": "abc"}) == (None, "abc")
    assert prompt_snapshot.extract_prompt(None) == (None, None)


def test_extract_recomputes_hash_from_content() -> None:
    content = "hello"
    assert prompt_snapshot.extract_prompt(
        {"prompt": {"content": content, "hash": "stale"}}
    ) == (content, prompt_snapshot.content_hash(content))


@pytest.mark.parametrize(
    "config",
    [
        {"prompt": ["not", "valid"]},
        {"prompt": {"content": 123}},
        {"prompt": {"content": "hello", "hash": 456}},
    ],
)
def test_validate_rejects_malformed_prompt(config) -> None:
    with pytest.raises(prompt_snapshot.PromptSnapshotError):
        prompt_snapshot.validate_prompt_snapshot(config)


def test_validate_rejects_hash_mismatch() -> None:
    with pytest.raises(prompt_snapshot.PromptSnapshotError):
        prompt_snapshot.validate_prompt_snapshot(
            {"prompt": {"content": "hello", "hash": "bad"}}
        )
    prompt_snapshot.validate_prompt_snapshot(
        {"prompt": {"content": "hello", "hash": prompt_snapshot.content_hash("hello")}}
    )
