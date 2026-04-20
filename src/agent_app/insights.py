from __future__ import annotations

from agent_app.llm_client import LLMClient
from agent_app.config import Settings

_INSIGHT_SCHEMA = {
    "summary": "string, 1-2 sentence campaign performance summary in Chinese",
    "recommendations": "array of strings, 2-3 actionable recommendations in Chinese",
    "best_angle": "string, which strategy angle performed best",
}

_INSIGHT_SYSTEM_PROMPT = (
    "你是一个营销数据分析专家。根据活动数据生成简洁的洞察和建议。\n"
    "用中文回答。保持专业简洁。\n"
    "返回符合 schema 的 JSON。"
)


def generate_campaign_insight(settings: Settings, performance: dict, campaign_name: str = "") -> dict:
    llm = LLMClient(settings)

    user_prompt = (
        f"活动名称: {campaign_name}\n"
        f"草稿总数: {performance.get('total_drafts', 0)}\n"
        f"已审批: {performance.get('approved', 0)}, 被阻止: {performance.get('blocked', 0)}, 待处理: {performance.get('draft', 0)}\n"
        f"回复总数: {performance.get('total_replies', 0)}\n"
        f"意图分布: {performance.get('intent_counts', {})}\n"
        f"策略角度效果: {performance.get('angle_stats', {})}\n"
        f"已抑制线索: {performance.get('suppressed_leads', 0)}\n\n"
        "请分析此活动效果，给出总结和建议。"
    )

    result, _usage = llm.generate_json(
        system_prompt=_INSIGHT_SYSTEM_PROMPT,
        user_prompt=user_prompt,
        schema_hint=_INSIGHT_SCHEMA,
    )
    return result
