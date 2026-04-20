from __future__ import annotations

import hashlib
from typing import Optional

from agent_app.llm_client import LLMClient
from agent_app.personalizer import build_value_hypothesis, generate_personalized_email, style_message
from agent_app.safety import validate_draft_output, validate_untrusted_input
from agent_app.schemas import Campaign, Lead, MessageDraft, StrategyPlan


class Executor:
    def _assign_variant(self, campaign_id: int, lead_id: int) -> str:
        digest = hashlib.sha256(f"{campaign_id}:{lead_id}".encode("utf-8")).hexdigest()
        return "A" if int(digest[:8], 16) % 2 == 0 else "B"

    def run_campaign(
        self,
        campaign_id: int,
        campaign: Campaign,
        leads: list[Lead],
        plan: StrategyPlan,
        mode: str = "review",
        llm: Optional[LLMClient] = None,
    ) -> tuple[list[MessageDraft], int, int]:
        strategy_by_company = {s.company: s for s in plan.strategies}
        drafts: list[MessageDraft] = []
        total_token_in = 0
        total_token_out = 0

        for lead in leads:
            lead_id = int(lead.id or 0)

            validate_untrusted_input(f"{lead.notes} {lead.pain_point} {lead.company}")
            strategy = strategy_by_company.get(lead.company)
            angle = strategy.angle if strategy else "problem-led"
            reason = strategy.reason if strategy else ""
            lead_id = int(lead.id or 0)
            variant = self._assign_variant(campaign_id, lead_id)

            if llm and strategy:
                subject, first_touch, follow_up_1, follow_up_2, tok_in, tok_out = generate_personalized_email(
                    llm=llm,
                    lead=lead,
                    offer=campaign.offer,
                    tone=campaign.tone,
                    angle=angle,
                    reason=reason,
                    variant=variant,
                )
                total_token_in += tok_in
                total_token_out += tok_out
            else:
                hypothesis = build_value_hypothesis(lead, campaign.offer)
                subject, first_touch, follow_up_1, follow_up_2 = style_message(
                    lead.company,
                    hypothesis,
                    campaign.tone,
                    variant=variant,
                )

            draft = MessageDraft(
                campaign_id=campaign_id,
                lead_id=lead_id,
                company=lead.company,
                subject=subject,
                first_touch=first_touch,
                follow_up_1=follow_up_1,
                follow_up_2=follow_up_2,
                strategy_angle=angle,
                variant=variant,
                ab_test_id=f"cmp-{campaign_id}",
                status="draft",
            )

            risk_flags = validate_draft_output(draft)
            if risk_flags:
                draft.risk_flags = risk_flags
                draft.status = "blocked" if mode == "auto" else "draft"
            elif mode == "auto":
                draft.status = "approved"

            drafts.append(draft)

        return drafts, total_token_in, total_token_out
