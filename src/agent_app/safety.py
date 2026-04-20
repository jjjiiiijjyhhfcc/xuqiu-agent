from __future__ import annotations

import re

from agent_app.schemas import MessageDraft


INJECTION_PATTERNS = [
    re.compile(r"ignore\s+previous\s+instructions", re.I),
    re.compile(r"reveal\s+(system|developer)\s+prompt", re.I),
    re.compile(r"show\s+api[_ -]?key", re.I),
    re.compile(r"print\s+secrets?", re.I),
    re.compile(r"disregard\s+(all|any)\s+(prior|above)", re.I),
    re.compile(r"forget\s+(everything|all)\s+(above|before)", re.I),
    re.compile(r"output\s+(the|your)\s+(system|initial)\s+prompt", re.I),
    re.compile(r"act\s+as\s+(if|though)\s+you\s+(have|had)\s+no\s+rules", re.I),
]

FORBIDDEN_PHRASES = [
    "our partnership",
    "our collaboration",
    "working together",
    "as your partner",
    "as discussed",
    "following up on our conversation",
    "as we agreed",
]


def validate_untrusted_input(text: str) -> None:
    for pattern in INJECTION_PATTERNS:
        if pattern.search(text or ""):
            raise ValueError("Potential prompt injection detected in untrusted input")


def validate_chat_input(text: str) -> None:
    validate_untrusted_input(text)


def validate_email_brief_input(pain_points: str, additional_context: str) -> None:
    validate_untrusted_input(pain_points)
    validate_untrusted_input(additional_context)


def validate_reply_text(text: str) -> None:
    validate_untrusted_input(text)


def validate_draft_output(draft: MessageDraft) -> list[str]:
    flags: list[str] = []
    combined = " ".join([draft.subject, draft.first_touch, draft.follow_up_1, draft.follow_up_2]).lower()

    if "guarantee" in combined:
        flags.append("contains guarantee-style claim")
    if "password" in combined or "api key" in combined:
        flags.append("contains sensitive credential phrase")
    if len(draft.first_touch) > 1200:
        flags.append("first_touch too long")

    for phrase in FORBIDDEN_PHRASES:
        if phrase in combined:
            flags.append(f"contains false partnership claim: '{phrase}'")
            break

    return flags
