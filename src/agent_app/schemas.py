from __future__ import annotations

from datetime import datetime
from typing import Literal, Optional

from pydantic import BaseModel, Field

ReplyIntent = Literal[
    "interested",
    "not_interested",
    "unsubscribe",
    "meeting_request",
    "out_of_office",
    "unknown",
]


class Lead(BaseModel):
    id: Optional[int] = None
    company: str = Field(min_length=1)
    website: str = ""
    industry: str = ""
    pain_point: str = ""
    notes: str = ""
    # 联系方式
    contact_name: str = ""
    contact_title: str = ""
    email: str = ""
    phone: str = ""
    linkedin: str = ""
    twitter: str = ""
    # 公司信息
    country: str = ""
    city: str = ""
    address: str = ""
    employee_size: str = ""
    revenue: str = ""
    business_model: str = ""  # B2B, B2C, B2B2C等
    founding_year: str = ""
    source: str = ""
    # 信息补全
    enrichment: Optional["LeadEnrichment"] = None


class Campaign(BaseModel):
    id: Optional[int] = None
    account_id: Optional[int] = None
    name: str = Field(min_length=1)
    offer: str = Field(min_length=1)
    tone: str = "professional"
    goal: str = "book discovery call"
    created_at: Optional[datetime] = None


class LeadStrategy(BaseModel):
    company: str
    angle: Literal["problem-led", "social-proof-led", "offer-led"]
    reason: str
    follow_up_days: list[int] = Field(default_factory=lambda: [3, 7])


class StrategyPlan(BaseModel):
    campaign_name: str
    segment_summary: str
    strategies: list[LeadStrategy]


class MessageDraft(BaseModel):
    campaign_id: int
    lead_id: int
    company: str
    subject: str
    first_touch: str
    follow_up_1: str
    follow_up_2: str
    strategy_angle: str
    variant: str = "A"
    ab_test_id: str = ""
    status: Literal["draft", "approved", "blocked"] = "draft"
    risk_flags: list[str] = Field(default_factory=list)


class UsageRecord(BaseModel):
    account_id: int
    month_key: str
    leads_generated: int = 0
    token_input: int = 0
    token_output: int = 0


class Account(BaseModel):
    id: Optional[int] = None
    name: str = Field(min_length=1)
    plan_tier: Literal["free", "pro", "scale"] = "free"
    billing_customer_id: str = ""
    billing_subscription_id: str = ""
    created_at: Optional[datetime] = None


class Reply(BaseModel):
    id: Optional[int] = None
    campaign_id: int
    lead_id: int
    draft_id: Optional[int] = None
    reply_text: str = Field(min_length=1)
    intent: ReplyIntent = "unknown"
    confidence: float = 0.0
    classifier_version: str = "rules-v1"
    created_at: Optional[datetime] = None
    classified_at: Optional[datetime] = None


# ── Enriched Lead ──────────────────────────────────────────────────────────────

class LeadEnrichment(BaseModel):
    """企业信息补全数据"""
    company_size: str = ""          # e.g. "50-200人"
    financing_stage: str = ""       # e.g. "A轮", "B轮", "上市公司"
    location: str = ""              # e.g. "深圳"
    business_description: str = ""  # 主营业务描述
    employee_growth: str = ""        # e.g. "快速扩张中"
    last_funding: str = ""          # 最近融资信息
    recent_news: str = ""           # 最近动态摘要
    tags: list[str] = Field(default_factory=list)   # e.g. ["跨境电商", "出海", "DTC品牌"]
    enrichment_source: str = ""     # "tianyancha", "qixinbao", "crawl", "llm_inference"
    enriched_at: Optional[datetime] = None


Lead.model_rebuild()


# ── Competitor / Signal Monitoring ────────────────────────────────────────────

class SignalTarget(BaseModel):
    """监控目标（竞品或目标客户公司）"""
    id: Optional[int] = None
    name: str = Field(min_length=1)
    type: Literal["competitor", "target_customer"] = "competitor"
    keywords: list[str] = Field(default_factory=list)  # 追踪关键词
    last_checked: Optional[datetime] = None
    is_active: bool = True


class SignalAlert(BaseModel):
    """信号警报"""
    id: Optional[int] = None
    target_id: int
    target_name: str = ""
    signal_type: str = ""          # "news", "funding", "hiring", "expansion"
    title: str = ""                # 信号标题
    summary: str = ""              # 摘要
    source_url: str = ""
    source_label: str = ""         # "36kr", "itjuzi", "官网"
    priority: Literal["hot", "warm", "cold"] = "warm"
    is_read: bool = False
    created_at: Optional[datetime] = None


# ── Email Generation ──────────────────────────────────────────────────────────

class EmailBrief(BaseModel):
    """邮件生成Brief"""
    id: Optional[int] = None
    company_name: str = Field(min_length=1, description="目标公司名称")
    target_product: str = Field(default="", description="我们的产品/服务")
    goal: str = Field(default="寻求合作", description="邮件目标")
    pain_points: str = Field(default="", description="已知痛点")
    additional_context: str = Field(default="", description="其它上下文")
    tone: str = "professional"    # "professional", "casual", "persuasive"
    created_at: Optional[datetime] = None


class GeneratedEmail(BaseModel):
    """生成的邮件"""
    id: Optional[int] = None
    brief_id: int
    subject: str = ""
    body: str = ""
    reasoning: str = ""            # 为什么这样写的解释
    lead_snapshot: str = ""       # 使用了哪些线索数据
    signal_snapshot: str = ""      # 使用了哪些信号数据
    model: str = ""
    created_at: Optional[datetime] = None
