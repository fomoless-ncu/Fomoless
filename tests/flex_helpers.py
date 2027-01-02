"""檢查 Flex 卡片用的小工具。"""


def texts_in(part: dict) -> list[str]:
    """由上到下、由左到右列出畫面上的所有文字，不管包了幾層 box。"""
    if part["type"] == "text":
        return [part["text"]]
    return [text for child in part.get("contents", []) for text in texts_in(child)]
