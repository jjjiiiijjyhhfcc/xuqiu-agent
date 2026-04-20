from __future__ import annotations

from agent_app.reply_classifier import classify_reply, classify_reply_rules


def test_rules_unsubscribe():
    intent, confidence, version = classify_reply_rules("Please unsubscribe me from this list")
    assert intent == "unsubscribe"
    assert confidence > 0.9
    assert version == "rules-v2"


def test_rules_meeting_request():
    intent, confidence, _ = classify_reply_rules("Can we schedule a call next week?")
    assert intent == "meeting_request"
    assert confidence >= 0.8


def test_classify_reply_defaults_to_rules():
    intent, _, version = classify_reply("Not interested for now", mode="rules")
    assert intent == "not_interested"
    assert version == "rules-v2"
