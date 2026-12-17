"""提示词快照：从任务 config_snapshot 提取内容与哈希，保证历史评测可追溯。

约定（兼容历史形态）：
- ``config_snapshot["prompt"]`` 可以是字符串，表示完整提示词内容；
- 也可以是对象，支持 ``content``/``text`` 与 ``hash``/``content_hash``；
- 只含 ``version`` 等元信息的对象视为合法但内容不可用，提取结果为空；
- 顶层 ``prompt_content``/``prompt_hash`` 作为兜底来源；
- 同时提供内容与哈希时必须一致，否则拒绝配置。
"""

import hashlib


class PromptSnapshotError(ValueError):
    """提示词快照格式或哈希不一致。"""


def content_hash(content: str) -> str:
    return hashlib.sha256(content.encode("utf-8")).hexdigest()


def _read_prompt(config: dict | None) -> tuple[str | None, str | None]:
    if not isinstance(config, dict):
        return None, None
    content: str | None = None
    digest: str | None = None
    prompt = config.get("prompt")
    if isinstance(prompt, str):
        if prompt:
            content = prompt
    elif isinstance(prompt, dict):
        raw = prompt.get("content", prompt.get("text"))
        if raw is not None and not isinstance(raw, str):
            raise PromptSnapshotError("config_snapshot.prompt.content must be a string")
        if raw:
            content = raw
        raw_hash = prompt.get("hash", prompt.get("content_hash"))
        if raw_hash is not None and not isinstance(raw_hash, str):
            raise PromptSnapshotError("config_snapshot.prompt.hash must be a string")
        if raw_hash:
            digest = raw_hash
    elif prompt is not None:
        raise PromptSnapshotError("config_snapshot.prompt must be a string or object")
    if content is None and isinstance(config.get("prompt_content"), str):
        content = config["prompt_content"] or None
    if digest is None and isinstance(config.get("prompt_hash"), str):
        digest = config["prompt_hash"] or None
    return content, digest


def validate_prompt_snapshot(config: dict | None) -> None:
    """校验提示词快照；内容和哈希同时存在时必须一致。"""
    content, digest = _read_prompt(config)
    if content is not None and digest is not None and digest != content_hash(content):
        raise PromptSnapshotError(
            "config_snapshot.prompt.hash does not match prompt content"
        )


def extract_prompt(config: dict | None) -> tuple[str | None, str | None]:
    """返回 (提示词内容, 内容哈希)；内容缺失时哈希可能来自上游声明。"""
    content, digest = _read_prompt(config)
    if content is not None:
        # 以实际内容重算，避免上游哈希与内容不一致时留下脏数据
        return content, content_hash(content)
    return None, digest
