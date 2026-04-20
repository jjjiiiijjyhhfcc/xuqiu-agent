from __future__ import annotations

from agent_app.llm_client import LLMClient
from agent_app.config import Settings

_ACTION_SCHEMA = {
    "action": "string, one of: schedule_meeting, follow_up, suppress, wait",
    "suggested_reply": "string, suggested email reply to send (empty if suppress/wait)",
    "reason": "string, brief explanation of the recommended action",
}

_ACTION_SYSTEM_PROMPT = (
    "You are a sales reply analyst. Given a lead's reply to a cold outreach email, "
    "recommend the best next action and draft a suggested response if applicable.\n"
    "Rules:\n"
    "- For 'unsubscribe' or 'not_interested' replies: action=suppress, suggested_reply empty\n"
    "- For 'meeting_request': action=schedule_meeting, include a brief suggested reply proposing times\n"
    "- For 'interested': action=follow_up, include a brief suggested reply\n"
    "- For 'out_of_office': action=wait, suggested_reply empty, note the return date if mentioned\n"
    "- Keep suggested replies under 100 words\n"
    "- Do NOT claim existing business relationships\n"
    "- Respond with valid JSON matching the schema."
)


def generate_reply_action(
    settings: Settings,
    intent: str,
    reply_text: str,
    company: str = "",
    original_subject: str = "",
) -> dict:
    llm = LLMClient(settings)

    user_prompt = (
        f"Company: {company}\n"
        f"Original subject: {original_subject}\n"
        f"Detected intent: {intent}\n"
        f"Reply text: {reply_text}\n\n"
        "Based on this reply, recommend the next action."
    )

    result, _usage = llm.generate_json(
        system_prompt=_ACTION_SYSTEM_PROMPT,
        user_prompt=user_prompt,
        schema_hint=_ACTION_SCHEMA,
    )
    return result
