"""
邮件全自动化生成服务
销售输入Brief → 检索客户情报+竞品动态 → LLM生成个性化邮件
"""
from __future__ import annotations

import asyncio
from datetime import datetime
from typing import Optional

from agent_app.config import Settings
from agent_app.llm_client import LLMClient
from agent_app.schemas import EmailBrief, GeneratedEmail, LeadEnrichment, SignalAlert


# ── 情报整合 ────────────────────────────────────────────────────────────────

def _build_intel_context(
    enrichment: Optional[LeadEnrichment],
    signals: list[SignalAlert],
    company_name: str,
) -> str:
    """构建发送给LLM的情报上下文"""
    parts = []

    # 目标公司基本信息
    if enrichment:
        parts.append("【目标公司情报】")
        if enrichment.business_description:
            parts.append(f"主营业务：{enrichment.business_description}")
        if enrichment.industry:
            parts.append(f"行业：{enrichment.industry}")
        if enrichment.location:
            parts.append(f"所在地：{enrichment.location}")
        if enrichment.company_size:
            parts.append(f"人员规模：{enrichment.company_size}")
        if enrichment.financing_stage:
            parts.append(f"融资阶段：{enrichment.financing_stage}")
        if enrichment.employee_growth:
            parts.append(f"人员动态：{enrichment.employee_growth}")
        if enrichment.recent_news:
            parts.append(f"近期动态：{enrichment.recent_news}")
        if enrichment.tags:
            parts.append(f"相关标签：{', '.join(enrichment.tags)}")

    # 信号情报
    if signals:
        hot_signals = [s for s in signals if s.priority == "hot"]
        warm_signals = [s for s in signals if s.priority == "warm"]
        if hot_signals:
            parts.append("\n【重要信号（hot）】")
            for s in hot_signals:
                parts.append(f"• {s.title}：{s.summary}（来源：{s.source_label}）")
        if warm_signals:
            parts.append("\n【一般信号】")
            for s in warm_signals[:5]:
                parts.append(f"• {s.title}：{s.summary}（来源：{s.source_label}）")

    if not parts:
        parts.append(f"暂无详细情报，仅知道公司名为「{company_name}」。")

    return "\n".join(parts)


def _select_relevant_signals(signals: list[SignalAlert], count: int = 3) -> str:
    """选择最相关的信号用于邮件个性化"""
    if not signals:
        return "（无最新信号）"

    # 优先hot信号，其次按时间
    sorted_signals = sorted(
        signals,
        key=lambda s: (0 if s.priority == "hot" else 1, s.created_at or datetime.min),
    )
    selected = sorted_signals[:count]
    return "\n".join(f"• {s.title}：{s.summary}" for s in selected)


# ── 邮件生成 ────────────────────────────────────────────────────────────────

import warnings


async def generate_email_from_brief(
    brief: EmailBrief,
    enrichment: Optional[LeadEnrichment] = None,
    signals: list[SignalAlert] = None,
) -> GeneratedEmail:
    """
    基于Brief和情报生成个性化邮件
    """
    warnings.warn("generate_email_from_brief is deprecated, use react_agent.AgentExecutor instead", DeprecationWarning, stacklevel=2)
    signals = signals or []
    llm = LLMClient(Settings())

    intel_context = _build_intel_context(enrichment, signals, brief.company_name)
    relevant_signals = _select_relevant_signals(signals)

    # 语气选择
    tone_map = {
        "professional": "专业、简洁、有价值，不套话",
        "casual": "轻松友好，像和人聊天，不正式",
        "persuasive": "有说服力，强调价值主张",
    }
    tone_instruction = tone_map.get(brief.tone, tone_map["professional"])

    # 生成邮件
    system_prompt = f"""你是一个顶级的B2B销售邮件撰写专家，专注于跨境电商/DTC品牌行业。

你的邮件必须满足以下标准：
1. {tone_instruction}
2. 邮件必须高度个性化，基于【情报上下文】中的真实信息
3. 每封邮件都要有一个独特的"钩子"（开场白），基于目标公司的具体情况
4. 不要使用通用的开场白（如"希望您收到邮件时一切顺利"）
5. 正文控制在150字以内（简洁有力）
6. 邮件要有明确的行动号召（CTA）

输出JSON格式，包含：
- subject: 邮件主题（简短有力，不超过50字）
- body: 邮件正文（包含称呼、正文、落款，保持专业格式）
- reasoning: 30字以内解释你为什么这样写（使用了哪个信号/情报作为开场钩子）"""

    user_prompt = f"""【任务】
为以下客户生成一封个性化邮件。

【我们的产品/服务】
{brief.target_product or "（未指定）"}

【邮件目标】
{brief.goal}

【已知痛点】
{brief.pain_points or "（未提供，尝试从情报中推断）"}

【目标公司情报】
{intel_context}

【可用的最新信号】（选择性使用作为邮件开场钩子）
{relevant_signals}

请生成邮件。"""

    schema_hint = {
        "subject": "",
        "body": "",
        "reasoning": ""
    }

    result, usage = llm.generate_json(
        system_prompt=system_prompt,
        user_prompt=user_prompt,
        schema_hint=schema_hint,
        timeout=40.0,
    )

    # 构建信号快照
    signal_snapshot = "\n".join(
        f"[{s.priority.upper()}] {s.title}: {s.summary}"
        for s in signals[:5]
    ) if signals else "无"

    # 构建线索快照
    lead_snapshot = ""
    if enrichment:
        lead_snapshot = "; ".join(
            filter(None,
                [enrichment.industry, enrichment.location, enrichment.company_size,
                 enrichment.financing_stage, enrichment.business_description]
            )
        )

    return GeneratedEmail(
        brief_id=brief.id or 0,
        subject=result.get("subject", ""),
        body=result.get("body", ""),
        reasoning=result.get("reasoning", ""),
        lead_snapshot=lead_snapshot,
        signal_snapshot=signal_snapshot,
        model=Settings().default_model,
        created_at=datetime.utcnow(),
    )


async def regenerate_email(
    brief: EmailBrief,
    previous_email: GeneratedEmail,
    feedback: str,
    enrichment: Optional[LeadEnrichment] = None,
    signals: list[SignalAlert] = None,
) -> GeneratedEmail:
    """
    根据反馈重新生成邮件
    """
    signals = signals or []
    llm = LLMClient(Settings())

    intel_context = _build_intel_context(enrichment, signals, brief.company_name)

    system_prompt = """你是一个顶级的B2B销售邮件撰写专家。
根据用户反馈重新生成邮件，保持原有情报不变。
返回JSON格式，包含：subject, body, reasoning。"""

    user_prompt = f"""【原邮件】
主题：{previous_email.subject}
正文：{previous_email.body}

【用户反馈】
{feedback}

【目标公司情报】
{intel_context}

请根据反馈重新生成邮件。"""

    schema_hint = {"subject": "", "body": "", "reasoning": ""}

    result, _ = llm.generate_json(
        system_prompt=system_prompt,
        user_prompt=user_prompt,
        schema_hint=schema_hint,
        timeout=40.0,
    )

    return GeneratedEmail(
        brief_id=brief.id or 0,
        subject=result.get("subject", ""),
        body=result.get("body", ""),
        reasoning=result.get("reasoning", ""),
        lead_snapshot=previous_email.lead_snapshot,
        signal_snapshot=previous_email.signal_snapshot,
        model=Settings().default_model,
        created_at=datetime.utcnow(),
    )
