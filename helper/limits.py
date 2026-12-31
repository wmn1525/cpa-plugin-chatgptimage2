"""ChatGPT 网页无图回复、额度耗尽、限流与内容政策拒图分类器。

分类规则与等待时长解析参考 basketikun/chatgpt2api (internal/service/image_limits.go)。
"""

from __future__ import annotations

import re
from dataclasses import dataclass
from typing import Any

from helper.errors import HelperError, UpstreamError

_POLICY_RE = re.compile(
    r"(内容政策|安全政策|使用政策|安全规范|安全規範|内容规范|內容規範|内容安全|內容安全|"
    r"违反.*政策|違反.*政策|不符合.*政策|不当内容|不當內容|版权|版權|未成年|"
    r"content\s+policy|usage\s+polic|safety\s+(?:polic|guideline)|"
    r"violat(?:es?|ing)\s+(?:our\s+)?(?:content|usage|safety)?\s*polic|copyright)",
    re.IGNORECASE,
)
_QUOTA_RE = re.compile(
    r"(套餐.*?(?:额度|額度|配额|配額)不足|(?:额度|額度|配额|配額)不足.*?(?:图像|圖像|图片|圖片)|"
    r"(?:会有|會有)更多(?:额度|額度|配额|配額)可用|"
    r"(?:已)?(?:达到|達到|超出|超过|超過).*?(?:图像|圖像|图片|圖片|每日|使用).*?(?:上限|限额|限額)|"
    r"(?:每日|今日|今天)(?:的)?(?:使用|生图|生圖|图片|圖片|图像|圖像)?(?:上限|限额|限額)|"
    r"(?:图像|圖像|图片|圖片|生图|生圖)(?:生成)?(?:额度|額度|配额|配額)(?:已)?(?:用完|耗尽|耗盡|不足)|"
    r"plan\s+limit.*image|limit\s+for\s+(?:creating|generating)\s+images|"
    r"image\s+generation\s+limit|daily\s+(?:image\s+)?limit|"
    r"more\s+(?:images?\s+)?will\s+be\s+available\s+after|"
    r"reached.*image.*(?:limit|cap)|out\s+of\s+image\s+(?:generation\s+)?(?:credits|quota))",
    re.IGNORECASE,
)
_RATE_LIMIT_RE = re.compile(
    r"((?:频率|頻率)限制|(?:请求|請求)(?:过于|過於)(?:频繁|頻繁)|生成.*?(?:过于|過於)(?:频繁|頻繁)|"
    r"(?:触发|觸發)了.*?(?:系统|系統)?(?:频率|頻率)?(?:限制|限流)|"
    r"rate\s*limit|too\s+many\s+requests|generating\s+images\s+too\s+quickly|slow\s+down)",
    re.IGNORECASE,
)
_TECHNICAL_RE = re.compile(
    r"(图像生成失败|圖像生成失敗|图片生成失败|圖片生成失敗|遇到技[术術][错錯誤]|技[术術]故障|"
    r"生[图圖]服[务務].*?(?:异常|異常|故障)|technical\s+(?:error|issue)|image\s+generation\s+failed)",
    re.IGNORECASE,
)

_CN_HOUR_MIN_RE = re.compile(
    r"(\d+)\s*\*{0,2}\s*(?:个)?(?:小时|小時)\s*(?:零|又)?\s*\*{0,2}\s*(\d+)\s*\*{0,2}\s*(?:分钟|分鐘|分)"
)
_CN_DURATION_RE = re.compile(
    r"(?:请|請|等待约?|等约?|约|約|需等待|需要等待约?)\s*\*{0,2}\s*(\d+)\s*\*{0,2}\s*(?:个)?(小时|小時|分钟|分鐘|秒)"
)
_CN_DURATION_LOOSE_RE = re.compile(
    r"\*{0,2}\s*(\d+)\s*\*{0,2}\s*(?:个)?(小时|小時|分钟|分鐘|秒)(?:\s*(?:内|內|后|後))"
)
_EN_HOUR_MIN_RE = re.compile(r"(\d+)\s*(?:hours?|hrs?)\s*(?:and\s*)?(\d+)\s*(?:minutes?|mins?)", re.IGNORECASE)
_EN_DURATION_RE = re.compile(
    r"(?:in|wait(?:\s+about)?|after|for)\s*\*{0,2}\s*(\d+)\s*\*{0,2}\s*(hours?|hrs?|minutes?|mins?|seconds?|secs?)\b",
    re.IGNORECASE,
)


@dataclass
class TextClassification:
    """保存无图助手回复的确定性分类结果。"""

    kind: str
    status_code: int = 502
    code: str = "upstream_error"
    retryable: bool = False
    cooldown_seconds: float | None = None


def _clamp(value: float, low: float, high: float) -> float:
    """把冷却时长限制在安全区间内。"""
    return max(low, min(high, value))


def parse_wait_seconds(text: str) -> float | None:
    """从中英文限流文案提取相对等待秒数，并附加安全缓冲。"""
    for pattern in (_CN_HOUR_MIN_RE, _EN_HOUR_MIN_RE):
        match = pattern.search(text)
        if match:
            hours, minutes = int(match.group(1)), int(match.group(2))
            if hours > 0 or minutes > 0:
                return float(hours * 3600 + minutes * 60 + 60)
    for pattern in (_CN_DURATION_RE, _CN_DURATION_LOOSE_RE):
        match = pattern.search(text)
        if match:
            amount, unit = int(match.group(1)), match.group(2)
            if amount <= 0:
                continue
            if unit in ("小时", "小時"):
                return float(amount * 3600 + 60)
            if unit in ("分钟", "分鐘"):
                return float(amount * 60 + 30)
            return float(amount + 15)
    match = _EN_DURATION_RE.search(text)
    if match:
        amount, unit = int(match.group(1)), match.group(2).lower()
        if amount > 0:
            if unit.startswith("h"):
                return float(amount * 3600 + 60)
            if unit.startswith("m"):
                return float(amount * 60 + 30)
            return float(amount + 15)
    return None


def classify_assistant_no_image_text(text: str) -> TextClassification:
    """按优先级分类无图回复：政策拒图 > 额度耗尽 > 频率限制 > 技术故障 > 未知。"""
    trimmed = str(text or "").strip()
    if not trimmed:
        return TextClassification(kind="unknown")
    if _POLICY_RE.search(trimmed):
        return TextClassification(kind="content_policy", status_code=400, code="content_policy_violation", retryable=False)
    if _QUOTA_RE.search(trimmed):
        wait = parse_wait_seconds(trimmed)
        cooldown = _clamp(wait, 120.0, 86400.0) if wait is not None else 900.0
        return TextClassification(kind="image_quota", status_code=429, code="insufficient_quota",
                                  retryable=True, cooldown_seconds=cooldown)
    if _RATE_LIMIT_RE.search(trimmed):
        wait = parse_wait_seconds(trimmed)
        cooldown = _clamp(wait, 60.0, 7200.0) if wait is not None else 180.0
        return TextClassification(kind="image_rate_limit", status_code=429, code="rate_limit_exceeded",
                                  retryable=True, cooldown_seconds=cooldown)
    if _TECHNICAL_RE.search(trimmed):
        return TextClassification(kind="technical_error", status_code=502, code="upstream_error",
                                  retryable=True, cooldown_seconds=30.0)
    return TextClassification(kind="unknown")


def raise_for_no_image_text(text: str, force_error: bool = False) -> None:
    """根据无图文本分类结果立即抛出对应的 HTTP 错误。"""
    trimmed = str(text or "").strip()
    decision = classify_assistant_no_image_text(trimmed)
    if decision.kind == "content_policy":
        raise HelperError(trimmed, 400, "content_policy_violation")
    if decision.kind in ("image_quota", "image_rate_limit", "technical_error"):
        raise UpstreamError(trimmed, decision.status_code, decision.retryable,
                            decision.code, decision.cooldown_seconds)
    if force_error:
        raise UpstreamError(trimmed or "ChatGPT 网页图像生成失败", 502, True)


def _join_text_parts(content: Any) -> str:
    """提取消息 content.parts 中的全部文本片段。"""
    if not isinstance(content, dict):
        return ""
    parts = content.get("parts")
    if not isinstance(parts, list):
        return ""
    return "".join(part for part in parts if isinstance(part, str))


def extract_sse_assistant_text(event: Any) -> tuple[str, bool]:
    """从 SSE 事件提取助手文本增量与 is_error 标记，忽略用户消息以免误判。"""
    if not isinstance(event, dict):
        return "", False
    # 兼容完整 message 快照事件。
    containers = [event]
    nested = event.get("v")
    if isinstance(nested, dict):
        containers.append(nested)
    for item in containers:
        message = item.get("message")
        if isinstance(message, dict):
            role = str((message.get("author") or {}).get("role") or "").lower()
            if role == "user":
                return "", False
            meta = message.get("metadata") if isinstance(message.get("metadata"), dict) else {}
            is_error = bool(meta.get("is_error"))
            text = _join_text_parts(message.get("content"))
            if role == "assistant" or is_error:
                return text, is_error
    # 兼容 v1 JSON-patch 增量文本事件。
    path = str(event.get("p") or "")
    op = str(event.get("o") or "")
    value = event.get("v")
    if path.startswith("/message/content/parts") and op in ("append", "replace") and isinstance(value, str):
        return value, False
    if op == "patch" and isinstance(value, list):
        pieces: list[str] = []
        for patch_item in value:
            if not isinstance(patch_item, dict):
                continue
            p_path = str(patch_item.get("p") or "")
            p_op = str(patch_item.get("o") or "")
            p_val = patch_item.get("v")
            if p_path.startswith("/message/content/parts") and p_op in ("append", "replace") and isinstance(p_val, str):
                pieces.append(p_val)
        if pieces:
            return "".join(pieces), False
    return "", False


def extract_conversation_diagnostics(payload: Any) -> tuple[str, str]:
    """从 conversation 文档提取 (错误文本, 助手文本)，忽略用户消息。"""
    if not isinstance(payload, dict):
        return "", ""
    mapping = payload.get("mapping")
    if not isinstance(mapping, dict):
        return "", ""
    error_texts: list[str] = []
    assistant_texts: list[str] = []
    for node in mapping.values():
        if not isinstance(node, dict):
            continue
        message = node.get("message")
        if not isinstance(message, dict):
            continue
        role = str((message.get("author") or {}).get("role") or "").lower()
        if role == "user":
            continue
        text = _join_text_parts(message.get("content")).strip()
        if not text:
            continue
        meta = message.get("metadata") if isinstance(message.get("metadata"), dict) else {}
        if meta.get("is_error"):
            error_texts.append(text)
        elif role == "assistant":
            assistant_texts.append(text)
    return "\n".join(error_texts).strip(), "\n".join(assistant_texts).strip()
