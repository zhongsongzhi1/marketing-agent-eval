"""列表查询公用工具：关键字模糊匹配的 LIKE 通配符转义。"""


def like_pattern(keyword: str) -> str:
    """把用户输入转成安全的 ILIKE 模式（转义反斜杠、%、_）。"""

    escaped = (
        keyword.strip()
        .replace("\\", "\\\\")
        .replace("%", "\\%")
        .replace("_", "\\_")
    )
    return f"%{escaped}%"
