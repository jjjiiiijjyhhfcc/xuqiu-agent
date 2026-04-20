from __future__ import annotations

import re
from typing import Optional

from agent_app.llm_client import LLMClient
from agent_app.schemas import ReplyIntent


def classify_reply_rules(text: str) -> tuple[ReplyIntent, float, str]:
    value = (text or "").strip().lower()

    if not value:
        return "unknown", 0.0, "rules-v2"

    if re.search(r"\b(unsubscribe|remove me|stop emailing|do not contact)\b", value) or \
       re.search(r"(取消订阅|退订|不要再发|停止发送|移除我|请勿再|别再发)", value):
        return "unsubscribe", 0.99, "rules-v2"

    if re.search(r"\b(out of office|ooo|vacation|away until)\b", value) or \
       re.search(r"(不在办公室|出差中|休假|自动回复|外出|回来后再)", value):
        return "out_of_office", 0.95, "rules-v2"

    if re.search(r"\b(not interested|no thanks|not now|no need|no longer interested)\b", value) or \
       re.search(r"(不感兴趣|不需要|不考虑|暂不需要|没兴趣|不用了|谢谢不用)", value):
        return "not_interested", 0.9, "rules-v2"

    if re.search(r"\b(book|schedule|calendar|meeting|call next week|demo)\b", value) or \
       re.search(r"(约个时间|安排会议|什么时候方便|预约|电话聊|约一下|见面聊|线上会议|腾讯会议|zoom)", value):
        return "meeting_request", 0.85, "rules-v2"

    if re.search(r"\b(interested|sounds good|tell me more|send details|learn more)\b", value) or \
       re.search(r"(感兴趣|想了解|发点资料|详细说说|可以聊聊|挺好的|不错|了解一下|看看方案)", value):
        return "interested", 0.8, "rules-v2"

    return "unknown", 0.4, "rules-v2"


def classify_reply_with_llm(llm: LLMClient, text: str) -> tuple[ReplyIntent, float, str]:
    schema_hint = {
        "type": "object",
        "properties": {
            "intent": {
                "type": "string",
                "enum": [
                    "interested",
                    "not_interested",
                    "unsubscribe",
                    "meeting_request",
                    "out_of_office",
                    "unknown",
                ],
            },
            "confidence": {"type": "number"},
        },
        "required": ["intent", "confidence"],
    }
    payload, _ = llm.generate_json(
        system_prompt="You classify sales reply intent.",
        user_prompt=f"Reply text:\n{text}",
        schema_hint=schema_hint,
    )

    intent_raw = str(payload.get("intent", "unknown"))
    allowed = {
        "interested",
        "not_interested",
        "unsubscribe",
        "meeting_request",
        "out_of_office",
        "unknown",
    }
    intent: ReplyIntent = intent_raw if intent_raw in allowed else "unknown"

    confidence_raw = payload.get("confidence", 0.0)
    try:
        confidence = float(confidence_raw)
    except (TypeError, ValueError):
        confidence = 0.0

    return intent, max(0.0, min(1.0, confidence)), "llm-v1"


def classify_reply(text: str, mode: str = "rules", llm: Optional[LLMClient] = None) -> tuple[ReplyIntent, float, str]:
    selected = (mode or "rules").strip().lower()
    if selected == "llm" and llm is not None:
        return classify_reply_with_llm(llm, text)
    return classify_reply_rules(text)
