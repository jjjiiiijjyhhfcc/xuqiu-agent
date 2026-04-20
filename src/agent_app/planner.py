from __future__ import annotations

import json

from agent_app.llm_client import LLMClient
from agent_app.schemas import Campaign, Lead, StrategyPlan


PLAN_SCHEMA_HINT = {
    "campaign_name": "string",
    "segment_summary": "string",
    "strategies": [
        {
            "company": "string",
            "angle": "problem-led|social-proof-led|offer-led",
            "reason": "string",
            "follow_up_days": [3, 7],
        }
    ],
}


class Planner:
    BATCH_SIZE = 20

    def __init__(self, llm: LLMClient):
        self.llm = llm

    def _plan_batch(self, campaign: Campaign, leads: list[Lead]) -> tuple[StrategyPlan, int, int]:
        lead_payload = [lead.model_dump() for lead in leads]
        system_prompt = (
            "You are a sales outreach strategist. Output strict JSON only. "
            "Choose best outreach angle per company and concise reasons."
        )
        user_prompt = (
            f"Campaign: {campaign.model_dump_json()}\\n"
            f"Leads: {json.dumps(lead_payload, ensure_ascii=False)}\\n"
            "Return plan JSON matching schema hint."
        )
        raw, usage = self.llm.generate_json(system_prompt, user_prompt, PLAN_SCHEMA_HINT)
        plan = StrategyPlan.model_validate(raw)
        return plan, usage.input_tokens, usage.output_tokens

    def build_strategy(self, campaign: Campaign, leads: list[Lead]) -> tuple[StrategyPlan, int, int]:
        if len(leads) <= self.BATCH_SIZE:
            return self._plan_batch(campaign, leads)

        all_strategies = []
        total_in = 0
        total_out = 0
        segment_summaries = []

        for i in range(0, len(leads), self.BATCH_SIZE):
            batch = leads[i:i + self.BATCH_SIZE]
            plan, tok_in, tok_out = self._plan_batch(campaign, batch)
            all_strategies.extend(plan.strategies)
            total_in += tok_in
            total_out += tok_out
            if plan.segment_summary:
                segment_summaries.append(plan.segment_summary)

        merged = StrategyPlan(
            campaign_name=campaign.name,
            segment_summary="; ".join(segment_summaries) if segment_summaries else "",
            strategies=all_strategies,
        )
        return merged, total_in, total_out
