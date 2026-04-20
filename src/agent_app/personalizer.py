from __future__ import annotations

import json
from typing import Optional

from agent_app.llm_client import LLMClient
from agent_app.schemas import Lead


def build_value_hypothesis(lead: Lead, offer: str) -> str:
    industry = lead.industry or "your market"
    pain = lead.pain_point or "pipeline inefficiency"
    return f"For {lead.company} in {industry}, we can help address {pain} with {offer}."


def style_message(company: str, hypothesis: str, tone: str, variant: str = "A") -> tuple[str, str, str, str]:
    v = (variant or "A").upper().strip()

    if v == "B":
        subject = f"Quick idea to improve {company}'s conversion"
        first_touch = (
            f"Hi {company} team,\n\n"
            f"Noticed a potential bottleneck and drafted a practical hypothesis: {hypothesis}\n"
            f"If relevant, I can send a short benchmark-based action plan with expected impact ranges.\n\n"
            f"Best regards"
        )
        follow_up_1 = (
            f"Hi {company} team, sharing a quick follow-up. "
            f"If useful, I can send a concrete 3-step benchmark plan tailored to your funnel."
        )
        follow_up_2 = (
            f"Final note: if conversion improvement is a priority this quarter, "
            f"I can share examples and a suggested rollout sequence."
        )
    else:
        subject = f"Idea for {company}'s growth"
        first_touch = (
            f"Hi {company} team,\n\n"
            f"I noticed a likely opportunity: {hypothesis}\n"
            f"If useful, I can share a short action plan specific to your funnel.\n\n"
            f"Best regards"
        )

        follow_up_1 = (
            f"Hi {company} team, quick follow-up in case my earlier note was buried. "
            f"Happy to send a concise 3-step plan."
        )

        follow_up_2 = (
            f"Last note from me: if improving this quarter's conversion is relevant, "
            f"I can provide examples and next steps."
        )

    if tone.lower() == "casual":
        first_touch = first_touch.replace("Best regards", "Thanks")

    return subject, first_touch, follow_up_1, follow_up_2


_EMAIL_SCHEMA = {
    "subject": "string, email subject line",
    "first_touch": "string, initial outreach email body",
    "follow_up_1": "string, first follow-up email body",
    "follow_up_2": "string, second follow-up email body",
}

_EMAIL_SYSTEM_PROMPT = (
    "You are a B2B sales email writer. Write concise, professional cold outreach emails.\n"
    "Rules:\n"
    "- Do NOT claim or imply any existing business relationship, partnership, or prior contact.\n"
    "- Do NOT use guaranteed-results language.\n"
    "- Keep first_touch under 200 words, follow-ups under 100 words each.\n"
    "- Each email should feel personal and specific to the recipient's situation.\n"
    "- Respond with valid JSON matching the schema."
)


def generate_personalized_email(
    llm: LLMClient,
    lead: Lead,
    offer: str,
    tone: str,
    angle: str,
    reason: str,
    variant: str,
) -> tuple[str, str, str, str, int, int]:
    user_prompt = (
        f"Company: {lead.company}\n"
        f"Industry: {lead.industry or 'N/A'}\n"
        f"Pain point: {lead.pain_point or 'N/A'}\n"
        f"Notes: {lead.notes or 'N/A'}\n"
        f"Offer: {offer}\n"
        f"Tone: {tone}\n"
        f"Strategy angle: {angle}\n"
        f"Strategy reason: {reason}\n"
        f"Variant: {variant}\n\n"
        f"Generate a cold outreach email sequence (subject + 3 emails) tailored to this lead. "
        f"The strategy angle is '{angle}' — use this to shape the narrative approach. "
        f"The reason is: {reason} — weave this insight naturally into the emails."
    )

    result, usage = llm.generate_json(
        system_prompt=_EMAIL_SYSTEM_PROMPT,
        user_prompt=user_prompt,
        schema_hint=_EMAIL_SCHEMA,
    )

    return (
        str(result.get("subject", f"Idea for {lead.company}'s growth")),
        str(result.get("first_touch", "")),
        str(result.get("follow_up_1", "")),
        str(result.get("follow_up_2", "")),
        usage.input_tokens,
        usage.output_tokens,
    )
