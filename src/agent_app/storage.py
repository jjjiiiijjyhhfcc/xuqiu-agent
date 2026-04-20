from __future__ import annotations

import json
import sqlite3
from datetime import datetime, timezone
from pathlib import Path
from typing import Optional

from agent_app.schemas import (
    Account, Campaign, EmailBrief, GeneratedEmail,
    Lead, LeadEnrichment, MessageDraft, Reply,
    SignalAlert, SignalTarget,
)


class Storage:
    def __init__(self, db_path: str):
        self.db_path = db_path
        Path(db_path).parent.mkdir(parents=True, exist_ok=True)
        self.conn = sqlite3.connect(db_path)
        self.conn.row_factory = sqlite3.Row
        self.conn.execute("PRAGMA journal_mode=WAL")

    def init_db(self) -> None:
        cur = self.conn.cursor()
        cur.executescript(
            """
            CREATE TABLE IF NOT EXISTS schema_migrations (
                version TEXT PRIMARY KEY,
                applied_at TEXT NOT NULL
            );

            CREATE TABLE IF NOT EXISTS accounts (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                name TEXT NOT NULL UNIQUE,
                plan_tier TEXT NOT NULL DEFAULT 'free',
                billing_customer_id TEXT,
                billing_subscription_id TEXT,
                created_at TEXT NOT NULL
            );

            CREATE TABLE IF NOT EXISTS campaigns (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                account_id INTEGER,
                name TEXT NOT NULL,
                offer TEXT NOT NULL,
                tone TEXT NOT NULL,
                goal TEXT NOT NULL,
                created_at TEXT NOT NULL,
                FOREIGN KEY(account_id) REFERENCES accounts(id)
            );

            CREATE TABLE IF NOT EXISTS leads (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                company TEXT NOT NULL,
                website TEXT,
                industry TEXT,
                pain_point TEXT,
                notes TEXT
            );

            CREATE TABLE IF NOT EXISTS drafts (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                campaign_id INTEGER NOT NULL,
                lead_id INTEGER NOT NULL,
                company TEXT NOT NULL,
                subject TEXT NOT NULL,
                first_touch TEXT NOT NULL,
                follow_up_1 TEXT NOT NULL,
                follow_up_2 TEXT NOT NULL,
                strategy_angle TEXT NOT NULL,
                variant TEXT NOT NULL DEFAULT 'A',
                ab_test_id TEXT,
                status TEXT NOT NULL,
                risk_flags TEXT,
                FOREIGN KEY(campaign_id) REFERENCES campaigns(id),
                FOREIGN KEY(lead_id) REFERENCES leads(id)
            );

            CREATE TABLE IF NOT EXISTS plans (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                campaign_id INTEGER NOT NULL,
                payload_json TEXT NOT NULL,
                created_at TEXT NOT NULL,
                FOREIGN KEY(campaign_id) REFERENCES campaigns(id)
            );

            CREATE TABLE IF NOT EXISTS usage (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                account_id INTEGER NOT NULL,
                month_key TEXT NOT NULL,
                leads_generated INTEGER NOT NULL DEFAULT 0,
                token_input INTEGER NOT NULL DEFAULT 0,
                token_output INTEGER NOT NULL DEFAULT 0,
                UNIQUE(account_id, month_key),
                FOREIGN KEY(account_id) REFERENCES accounts(id)
            );

            CREATE TABLE IF NOT EXISTS replies (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                campaign_id INTEGER NOT NULL,
                lead_id INTEGER NOT NULL,
                draft_id INTEGER,
                reply_text TEXT NOT NULL,
                intent TEXT NOT NULL DEFAULT 'unknown',
                confidence REAL NOT NULL DEFAULT 0.0,
                classifier_version TEXT NOT NULL DEFAULT 'rules-v1',
                created_at TEXT NOT NULL,
                classified_at TEXT,
                FOREIGN KEY(campaign_id) REFERENCES campaigns(id),
                FOREIGN KEY(lead_id) REFERENCES leads(id),
                FOREIGN KEY(draft_id) REFERENCES drafts(id)
            );

            CREATE INDEX IF NOT EXISTS idx_replies_campaign ON replies(campaign_id);
            CREATE INDEX IF NOT EXISTS idx_replies_intent ON replies(intent);
            """
        )
        self.conn.commit()
        self._migrate_legacy_if_needed()
        self._migrate_v3_stripe_webhooks_if_needed()
        self._migrate_v4_lead_unique_if_needed()
        self._migrate_v5_lead_suppressions_if_needed()
        self._migrate_v6_signals_if_needed()
        self._migrate_v7_email_briefs_if_needed()
        self._migrate_v8_async_jobs_if_needed()
        self._migrate_v9_lead_contacts_if_needed()
        self._migrate_v10_signal_dedup_if_needed()
        self._migrate_v11_reply_actions_if_needed()
        self._migrate_v12_lead_source_if_needed()
        self._migrate_v11_users_if_needed()
        self._migrate_v13_users_active_if_needed()
        self._migrate_v14_conversations_if_needed()
        self._migrate_v15_campaign_leads_if_needed()
        self._migrate_v16_campaign_status_if_needed()
        self._migrate_v17_user_lockout_if_needed()
        self._migrate_v18_lead_enrichments_if_needed()
        self._migrate_v19_draft_audit_logs_if_needed()
        self._migrate_v20_email_brief_lead_if_needed()
        self._migrate_v21_email_send_log_if_needed()
        self._migrate_v22_scheduled_tasks_if_needed()
        self._migrate_v23_email_accounts_if_needed()
    def _table_columns(self, table: str) -> set[str]:
        cur = self.conn.cursor()
        rows = cur.execute(f"PRAGMA table_info({table})").fetchall()
        return {str(r["name"]) for r in rows}

    def _mark_migration(self, version: str) -> None:
        cur = self.conn.cursor()
        cur.execute(
            "INSERT OR IGNORE INTO schema_migrations(version, applied_at) VALUES (?, ?)",
            (version, datetime.now(timezone.utc).isoformat()),
        )
        self.conn.commit()

    def _migration_applied(self, version: str) -> bool:
        cur = self.conn.cursor()
        row = cur.execute("SELECT 1 FROM schema_migrations WHERE version = ?", (version,)).fetchone()
        return row is not None

    def _migrate_legacy_if_needed(self) -> None:
        if self._migration_applied("v2_legacy_upgrade"):
            return

        cur = self.conn.cursor()
        campaigns_cols = self._table_columns("campaigns")
        drafts_cols = self._table_columns("drafts")
        usage_cols = self._table_columns("usage")

        if "account_id" not in campaigns_cols:
            cur.execute("ALTER TABLE campaigns ADD COLUMN account_id INTEGER")

        if "variant" not in drafts_cols:
            cur.execute("ALTER TABLE drafts ADD COLUMN variant TEXT NOT NULL DEFAULT 'A'")
        if "ab_test_id" not in drafts_cols:
            cur.execute("ALTER TABLE drafts ADD COLUMN ab_test_id TEXT")

        if "account_id" not in usage_cols:
            cur.executescript(
                """
                ALTER TABLE usage RENAME TO usage_legacy;
                CREATE TABLE IF NOT EXISTS usage (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    account_id INTEGER NOT NULL,
                    month_key TEXT NOT NULL,
                    leads_generated INTEGER NOT NULL DEFAULT 0,
                    token_input INTEGER NOT NULL DEFAULT 0,
                    token_output INTEGER NOT NULL DEFAULT 0,
                    UNIQUE(account_id, month_key),
                    FOREIGN KEY(account_id) REFERENCES accounts(id)
                );
                """
            )

        self.conn.commit()
        self._mark_migration("v2_legacy_upgrade")

    def _migrate_v3_stripe_webhooks_if_needed(self) -> None:
        if self._migration_applied("v3_stripe_webhooks"):
            return

        cur = self.conn.cursor()
        cur.executescript(
            """
            CREATE TABLE IF NOT EXISTS stripe_webhook_events (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                event_id TEXT NOT NULL UNIQUE,
                event_type TEXT NOT NULL,
                customer_id TEXT,
                subscription_id TEXT,
                payload_json TEXT NOT NULL,
                status TEXT NOT NULL,
                error_message TEXT,
                processed_at TEXT,
                created_at TEXT NOT NULL
            );

            CREATE INDEX IF NOT EXISTS idx_stripe_webhook_events_status ON stripe_webhook_events(status);
            CREATE INDEX IF NOT EXISTS idx_stripe_webhook_events_customer_id ON stripe_webhook_events(customer_id);
            """
        )
        self.conn.commit()
        self._mark_migration("v3_stripe_webhooks")

    def _migrate_v4_lead_unique_if_needed(self) -> None:
        if self._migration_applied("v4_lead_unique_index"):
            return
        cur = self.conn.cursor()
        cur.execute("CREATE UNIQUE INDEX IF NOT EXISTS idx_leads_company_industry ON leads(company, COALESCE(industry, ''))")
        self.conn.commit()
        self._mark_migration("v4_lead_unique_index")

    def _migrate_v5_lead_suppressions_if_needed(self) -> None:
        if self._migration_applied("v5_lead_suppressions"):
            return
        cur = self.conn.cursor()
        cur.executescript(
            """
            CREATE TABLE IF NOT EXISTS lead_suppressions (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                lead_id INTEGER NOT NULL,
                reason TEXT NOT NULL DEFAULT 'unsubscribe',
                created_at TEXT NOT NULL,
                UNIQUE(lead_id),
                FOREIGN KEY(lead_id) REFERENCES leads(id)
            );

            CREATE INDEX IF NOT EXISTS idx_lead_suppressions_lead ON lead_suppressions(lead_id);
            """
        )
        self.conn.commit()
        self._mark_migration("v5_lead_suppressions")

    def get_or_create_account(self, name: str, plan_tier: str = "free") -> int:
        cur = self.conn.cursor()
        existing = cur.execute("SELECT id FROM accounts WHERE name = ?", (name,)).fetchone()
        if existing:
            return int(existing["id"])
        created_at = datetime.now(timezone.utc).isoformat()
        cur.execute(
            "INSERT INTO accounts(name, plan_tier, billing_customer_id, billing_subscription_id, created_at) VALUES (?, ?, '', '', ?)",
            (name, plan_tier, created_at),
        )
        self.conn.commit()
        return int(cur.lastrowid)

    def list_accounts(self) -> list[sqlite3.Row]:
        cur = self.conn.cursor()
        return list(cur.execute("SELECT * FROM accounts ORDER BY id ASC"))

    def set_account_plan(self, account_id: int, plan_tier: str) -> None:
        cur = self.conn.cursor()
        cur.execute("UPDATE accounts SET plan_tier = ? WHERE id = ?", (plan_tier, account_id))
        self.conn.commit()

    def get_account(self, account_id: int) -> Optional[sqlite3.Row]:
        cur = self.conn.cursor()
        return cur.execute("SELECT * FROM accounts WHERE id = ?", (account_id,)).fetchone()

    def get_account_by_billing_customer_id(self, customer_id: str) -> Optional[sqlite3.Row]:
        cur = self.conn.cursor()
        return cur.execute(
            "SELECT * FROM accounts WHERE billing_customer_id = ?",
            (customer_id,),
        ).fetchone()

    def set_account_billing(self, account_id: int, customer_id: Optional[str], subscription_id: Optional[str]) -> None:
        cur = self.conn.cursor()
        cur.execute(
            """
            UPDATE accounts
            SET billing_customer_id = ?,
                billing_subscription_id = ?
            WHERE id = ?
            """,
            ((customer_id or "").strip(), (subscription_id or "").strip(), account_id),
        )
        self.conn.commit()

    def get_account_plan(self, account_id: int) -> str:
        row = self.get_account(account_id)
        if not row:
            return "free"
        return str(row["plan_tier"] or "free")

    def ensure_default_account(self, name: str = "default") -> int:
        account_id = self.get_or_create_account(name=name, plan_tier="free")

        cur = self.conn.cursor()
        cur.execute("UPDATE campaigns SET account_id = ? WHERE account_id IS NULL", (account_id,))

        usage_cols = self._table_columns("usage")
        if "account_id" in usage_cols:
            legacy = cur.execute("SELECT name FROM sqlite_master WHERE type='table' AND name='usage_legacy'").fetchone()
            if legacy:
                rows = cur.execute("SELECT month_key, leads_generated, token_input, token_output FROM usage_legacy").fetchall()
                for r in rows:
                    cur.execute(
                        """
                        INSERT OR IGNORE INTO usage(account_id, month_key, leads_generated, token_input, token_output)
                        VALUES (?, ?, ?, ?, ?)
                        """,
                        (account_id, r["month_key"], r["leads_generated"], r["token_input"], r["token_output"]),
                    )
                cur.execute("DROP TABLE usage_legacy")

        self.conn.commit()
        return account_id

    def insert_campaign(self, campaign: Campaign, account_id: Optional[int] = None) -> int:
        cur = self.conn.cursor()
        created_at = datetime.now(timezone.utc).isoformat()
        actual_account_id = account_id if account_id is not None else campaign.account_id
        cur.execute(
            "INSERT INTO campaigns(account_id, name, offer, tone, goal, created_at) VALUES (?, ?, ?, ?, ?, ?)",
            (actual_account_id, campaign.name, campaign.offer, campaign.tone, campaign.goal, created_at),
        )
        self.conn.commit()
        return int(cur.lastrowid)

    def list_campaigns(self, account_id: Optional[int] = None) -> list[sqlite3.Row]:
        cur = self.conn.cursor()
        if account_id is None:
            return list(cur.execute("SELECT * FROM campaigns ORDER BY id DESC"))
        return list(cur.execute("SELECT * FROM campaigns WHERE account_id = ? ORDER BY id DESC", (account_id,)))

    def insert_leads(self, leads: list[Lead]) -> int:
        cur = self.conn.cursor()
        cur.executemany(
            """INSERT INTO leads(company, website, industry, pain_point, notes,
                contact_name, contact_title, email, phone, linkedin, twitter,
                country, city, address, employee_size, revenue, business_model, founding_year, source)
            VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)""",
            [(l.company, l.website, l.industry, l.pain_point, l.notes,
              l.contact_name, l.contact_title, l.email, l.phone, l.linkedin, l.twitter,
              l.country, l.city, l.address, l.employee_size, l.revenue, l.business_model, l.founding_year,
              l.source) for l in leads],
        )
        self.conn.commit()
        return int(cur.rowcount)

    def insert_leads_dedup(self, leads: list[Lead]) -> tuple[int, int]:
        cur = self.conn.cursor()
        inserted = 0
        skipped = 0
        for l in leads:
            existing = cur.execute(
                "SELECT id FROM leads WHERE company = ? AND COALESCE(industry, '') = COALESCE(?, '')",
                (l.company, l.industry),
            ).fetchone()
            if existing:
                skipped += 1
            else:
                cur.execute(
                    """INSERT INTO leads(company, website, industry, pain_point, notes,
                        contact_name, contact_title, email, phone, linkedin, twitter,
                        country, city, address, employee_size, revenue, business_model, founding_year, source)
                    VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)""",
                    (l.company, l.website, l.industry, l.pain_point, l.notes,
                     l.contact_name, l.contact_title, l.email, l.phone, l.linkedin, l.twitter,
                     l.country, l.city, l.address, l.employee_size, l.revenue, l.business_model, l.founding_year,
                     l.source),
                )
                inserted += 1
        self.conn.commit()
        return inserted, skipped

    def suppress_lead(self, lead_id: int, reason: str = "unsubscribe") -> None:
        cur = self.conn.cursor()
        created_at = datetime.now(timezone.utc).isoformat()
        cur.execute(
            "INSERT OR IGNORE INTO lead_suppressions(lead_id, reason, created_at) VALUES (?, ?, ?)",
            (lead_id, reason, created_at),
        )
        self.conn.commit()

    def is_lead_suppressed(self, lead_id: int) -> bool:
        cur = self.conn.cursor()
        row = cur.execute("SELECT 1 FROM lead_suppressions WHERE lead_id = ?", (lead_id,)).fetchone()
        return row is not None

    def list_suppressed_leads(self) -> list[sqlite3.Row]:
        cur = self.conn.cursor()
        return list(cur.execute("SELECT * FROM lead_suppressions ORDER BY id ASC"))

    def list_leads(self) -> list[sqlite3.Row]:
        cur = self.conn.cursor()
        return list(cur.execute("SELECT * FROM leads ORDER BY id ASC"))

    def count_leads(self) -> int:
        cur = self.conn.cursor()
        return int(cur.execute("SELECT COUNT(*) AS c FROM leads").fetchone()["c"])

    def list_leads_paged(self, offset: int = 0, limit: int = 50, search: str = "") -> list[sqlite3.Row]:
        cur = self.conn.cursor()
        if search:
            like = f"%{search}%"
            return list(cur.execute(
                "SELECT * FROM leads WHERE company LIKE ? OR industry LIKE ? OR city LIKE ? OR email LIKE ? ORDER BY id DESC LIMIT ? OFFSET ?",
                (like, like, like, like, limit, offset),
            ))
        return list(cur.execute("SELECT * FROM leads ORDER BY id DESC LIMIT ? OFFSET ?", (limit, offset)))

    def count_leads_filtered(self, search: str = "") -> int:
        cur = self.conn.cursor()
        if search:
            like = f"%{search}%"
            return int(cur.execute(
                "SELECT COUNT(*) AS c FROM leads WHERE company LIKE ? OR industry LIKE ? OR city LIKE ? OR email LIKE ?",
                (like, like, like, like),
            ).fetchone()["c"])
        return int(cur.execute("SELECT COUNT(*) AS c FROM leads").fetchone()["c"])

    def get_lead(self, lead_id: int) -> Optional[sqlite3.Row]:
        cur = self.conn.cursor()
        return cur.execute("SELECT * FROM leads WHERE id = ?", (lead_id,)).fetchone()

    def update_lead(self, lead_id: int, data: dict) -> None:
        allowed = {"company", "website", "industry", "pain_point", "notes",
                    "contact_name", "contact_title", "email", "phone", "linkedin", "twitter",
                    "country", "city", "address", "employee_size", "revenue", "business_model", "founding_year"}
        updates = {k: v for k, v in data.items() if k in allowed}
        if not updates:
            return
        set_clause = ", ".join(f"{k} = ?" for k in updates)
        values = list(updates.values()) + [lead_id]
        cur = self.conn.cursor()
        cur.execute(f"UPDATE leads SET {set_clause} WHERE id = ?", values)
        self.conn.commit()

    def insert_plan(self, campaign_id: int, payload_json: str) -> int:
        cur = self.conn.cursor()
        created_at = datetime.now(timezone.utc).isoformat()
        cur.execute(
            "INSERT INTO plans(campaign_id, payload_json, created_at) VALUES (?, ?, ?)",
            (campaign_id, payload_json, created_at),
        )
        self.conn.commit()
        return int(cur.lastrowid)

    def latest_plan_json(self, campaign_id: int) -> Optional[str]:
        cur = self.conn.cursor()
        row = cur.execute(
            "SELECT payload_json FROM plans WHERE campaign_id = ? ORDER BY id DESC LIMIT 1",
            (campaign_id,),
        ).fetchone()
        if not row:
            return None
        return str(row["payload_json"])

    def insert_draft(self, draft: MessageDraft) -> int:
        cur = self.conn.cursor()
        cur.execute(
            """
            INSERT INTO drafts(
                campaign_id, lead_id, company, subject, first_touch, follow_up_1, follow_up_2,
                strategy_angle, variant, ab_test_id, status, risk_flags
            )
            VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            """,
            (
                draft.campaign_id,
                draft.lead_id,
                draft.company,
                draft.subject,
                draft.first_touch,
                draft.follow_up_1,
                draft.follow_up_2,
                draft.strategy_angle,
                draft.variant,
                draft.ab_test_id,
                draft.status,
                ",".join(draft.risk_flags),
            ),
        )
        self.conn.commit()
        return int(cur.lastrowid)

    def get_draft(self, draft_id: int) -> Optional[sqlite3.Row]:
        cur = self.conn.cursor()
        return cur.execute("SELECT * FROM drafts WHERE id = ?", (draft_id,)).fetchone()

    def update_draft_status(self, draft_id: int, status: str) -> None:
        cur = self.conn.cursor()
        cur.execute("UPDATE drafts SET status = ? WHERE id = ?", (status, draft_id))
        self.conn.commit()

    def update_draft_content(
        self,
        draft_id: int,
        subject: str,
        first_touch: str,
        follow_up_1: str,
        follow_up_2: str,
    ) -> None:
        cur = self.conn.cursor()
        cur.execute(
            "UPDATE drafts SET subject = ?, first_touch = ?, follow_up_1 = ?, follow_up_2 = ? WHERE id = ?",
            (subject, first_touch, follow_up_1, follow_up_2, draft_id),
        )
        self.conn.commit()

    def list_drafts(self, campaign_id: int) -> list[sqlite3.Row]:
        cur = self.conn.cursor()
        return list(cur.execute("SELECT * FROM drafts WHERE campaign_id = ? ORDER BY id ASC", (campaign_id,)))

    def dashboard_stats(self) -> dict:
        """Single-pass aggregate stats for the dashboard, avoids N+1 queries."""
        cur = self.conn.cursor()
        total_campaigns = cur.execute("SELECT COUNT(*) AS c FROM campaigns").fetchone()["c"]
        total_drafts = cur.execute("SELECT COUNT(*) AS c FROM drafts").fetchone()["c"]
        total_approved = cur.execute("SELECT COUNT(*) AS c FROM drafts WHERE status='approved'").fetchone()["c"]
        total_blocked = cur.execute("SELECT COUNT(*) AS c FROM drafts WHERE status='blocked'").fetchone()["c"]
        total_replies = cur.execute("SELECT COUNT(*) AS c FROM replies").fetchone()["c"]

        intent_rows = cur.execute("SELECT intent, COUNT(*) AS cnt FROM replies GROUP BY intent").fetchall()
        intent_agg = {str(r["intent"]): int(r["cnt"]) for r in intent_rows}

        angle_rows = cur.execute("SELECT strategy_angle, COUNT(*) AS cnt FROM drafts GROUP BY strategy_angle").fetchall()
        angle_agg = {str(r["strategy_angle"]): int(r["cnt"]) for r in angle_rows}

        plan_rows = cur.execute("SELECT plan_tier, COUNT(*) AS cnt FROM accounts GROUP BY plan_tier").fetchall()
        plan_dist = {str(r["plan_tier"]): int(r["cnt"]) for r in plan_rows}

        account_campaigns = cur.execute(
            "SELECT a.id, a.name, a.plan_tier, COUNT(c.id) AS campaign_count "
            "FROM accounts a LEFT JOIN campaigns c ON c.account_id = a.id "
            "GROUP BY a.id ORDER BY a.id ASC"
        ).fetchall()
        accounts = [
            {"id": r["id"], "name": str(r["name"]), "plan_tier": str(r["plan_tier"]), "campaign_count": int(r["campaign_count"])}
            for r in account_campaigns
        ]

        return {
            "total_campaigns": total_campaigns,
            "total_drafts": total_drafts,
            "total_approved": total_approved,
            "total_blocked": total_blocked,
            "total_replies": total_replies,
            "intent_agg": intent_agg,
            "angle_agg": angle_agg,
            "plan_dist": plan_dist,
            "accounts": accounts,
        }

    def variant_stats(self, campaign_id: int) -> list[sqlite3.Row]:
        cur = self.conn.cursor()
        return list(
            cur.execute(
                "SELECT variant, COUNT(*) AS total FROM drafts WHERE campaign_id = ? GROUP BY variant ORDER BY variant",
                (campaign_id,),
            )
        )

    def insert_reply(self, reply: Reply) -> int:
        cur = self.conn.cursor()
        created_at = datetime.now(timezone.utc).isoformat()
        cur.execute(
            """
            INSERT INTO replies(campaign_id, lead_id, draft_id, reply_text, intent, confidence, classifier_version, created_at, classified_at)
            VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)
            """,
            (
                reply.campaign_id,
                reply.lead_id,
                reply.draft_id,
                reply.reply_text,
                reply.intent,
                reply.confidence,
                reply.classifier_version,
                created_at,
                reply.classified_at.isoformat() if reply.classified_at else None,
            ),
        )
        self.conn.commit()
        return int(cur.lastrowid)

    def list_replies(self, campaign_id: int) -> list[sqlite3.Row]:
        cur = self.conn.cursor()
        return list(cur.execute("SELECT * FROM replies WHERE campaign_id = ? ORDER BY id ASC", (campaign_id,)))

    def update_reply_classification(self, reply_id: int, intent: str, confidence: float, classifier_version: str) -> None:
        cur = self.conn.cursor()
        cur.execute(
            """
            UPDATE replies
            SET intent = ?, confidence = ?, classifier_version = ?, classified_at = ?
            WHERE id = ?
            """,
            (intent, confidence, classifier_version, datetime.now(timezone.utc).isoformat(), reply_id),
        )
        self.conn.commit()

    def reply_stats(self, campaign_id: int) -> list[sqlite3.Row]:
        cur = self.conn.cursor()
        return list(
            cur.execute(
                """
                SELECT r.intent, COALESCE(d.variant, 'NA') AS variant, COUNT(*) AS total
                FROM replies r
                LEFT JOIN drafts d ON d.id = r.draft_id
                WHERE r.campaign_id = ?
                GROUP BY r.intent, COALESCE(d.variant, 'NA')
                ORDER BY r.intent, variant
                """,
                (campaign_id,),
            )
        )

    def campaign_performance(self, campaign_id: int) -> dict:
        cur = self.conn.cursor()

        drafts = list(cur.execute("SELECT * FROM drafts WHERE campaign_id = ?", (campaign_id,)))
        total_drafts = len(drafts)
        approved = sum(1 for d in drafts if str(d["status"]) == "approved")
        blocked = sum(1 for d in drafts if str(d["status"]) == "blocked")
        draft_count = sum(1 for d in drafts if str(d["status"]) == "draft")

        replies = list(cur.execute("SELECT * FROM replies WHERE campaign_id = ?", (campaign_id,)))
        total_replies = len(replies)

        intent_counts: dict[str, int] = {}
        for r in replies:
            intent = str(r["intent"])
            intent_counts[intent] = intent_counts.get(intent, 0) + 1

        angle_stats: dict[str, dict] = {}
        for d in drafts:
            angle = str(d["strategy_angle"])
            if angle not in angle_stats:
                angle_stats[angle] = {"total": 0, "approved": 0, "blocked": 0, "replies": 0, "interested": 0}
            angle_stats[angle]["total"] += 1
            if str(d["status"]) == "approved":
                angle_stats[angle]["approved"] += 1
            if str(d["status"]) == "blocked":
                angle_stats[angle]["blocked"] += 1
            draft_id = int(d["id"])
            for r in replies:
                if r["draft_id"] is not None and int(r["draft_id"]) == draft_id:
                    angle_stats[angle]["replies"] += 1
                    if str(r["intent"]) == "interested" or str(r["intent"]) == "meeting_request":
                        angle_stats[angle]["interested"] += 1

        suppressed = len(self.list_suppressed_leads())

        return {
            "total_drafts": total_drafts,
            "approved": approved,
            "blocked": blocked,
            "draft": draft_count,
            "total_replies": total_replies,
            "intent_counts": intent_counts,
            "angle_stats": angle_stats,
            "suppressed_leads": suppressed,
        }

    def campaign_account_id(self, campaign_id: int) -> Optional[int]:
        cur = self.conn.cursor()
        row = cur.execute("SELECT account_id FROM campaigns WHERE id = ?", (campaign_id,)).fetchone()
        if not row or row["account_id"] is None:
            return None
        return int(row["account_id"])

    def update_usage(self, account_id: int, month_key: str, leads_delta: int, token_in_delta: int, token_out_delta: int) -> None:
        cur = self.conn.cursor()
        existing = cur.execute(
            "SELECT * FROM usage WHERE account_id = ? AND month_key = ?",
            (account_id, month_key),
        ).fetchone()
        if existing:
            cur.execute(
                """
                UPDATE usage
                SET leads_generated = leads_generated + ?,
                    token_input = token_input + ?,
                    token_output = token_output + ?
                WHERE account_id = ? AND month_key = ?
                """,
                (leads_delta, token_in_delta, token_out_delta, account_id, month_key),
            )
        else:
            cur.execute(
                """
                INSERT INTO usage(account_id, month_key, leads_generated, token_input, token_output)
                VALUES (?, ?, ?, ?, ?)
                """,
                (account_id, month_key, leads_delta, token_in_delta, token_out_delta),
            )
        self.conn.commit()

    def get_usage(self, account_id: int, month_key: str) -> Optional[sqlite3.Row]:
        cur = self.conn.cursor()
        return cur.execute(
            "SELECT * FROM usage WHERE account_id = ? AND month_key = ?",
            (account_id, month_key),
        ).fetchone()

    def insert_webhook_event_if_new(
        self,
        *,
        event_id: str,
        event_type: str,
        customer_id: Optional[str],
        subscription_id: Optional[str],
        payload_json: str,
    ) -> bool:
        cur = self.conn.cursor()
        created_at = datetime.now(timezone.utc).isoformat()
        cur.execute(
            """
            INSERT OR IGNORE INTO stripe_webhook_events(
                event_id, event_type, customer_id, subscription_id, payload_json, status, error_message, processed_at, created_at
            )
            VALUES (?, ?, ?, ?, ?, 'received', NULL, NULL, ?)
            """,
            (
                event_id,
                event_type,
                (customer_id or None),
                (subscription_id or None),
                payload_json,
                created_at,
            ),
        )
        self.conn.commit()
        return cur.rowcount == 1

    def mark_webhook_processed(self, event_id: str) -> None:
        cur = self.conn.cursor()
        cur.execute(
            """
            UPDATE stripe_webhook_events
            SET status = 'processed',
                error_message = NULL,
                processed_at = ?
            WHERE event_id = ?
            """,
            (datetime.now(timezone.utc).isoformat(), event_id),
        )
        self.conn.commit()

    def mark_webhook_failed(self, event_id: str, error_message: str) -> None:
        cur = self.conn.cursor()
        cur.execute(
            """
            UPDATE stripe_webhook_events
            SET status = 'failed',
                error_message = ?,
                processed_at = ?
            WHERE event_id = ?
            """,
            (error_message[:500], datetime.now(timezone.utc).isoformat(), event_id),
        )
        self.conn.commit()

    def mark_webhook_ignored(self, event_id: str) -> None:
        cur = self.conn.cursor()
        cur.execute(
            """
            UPDATE stripe_webhook_events
            SET status = 'ignored',
                error_message = NULL,
                processed_at = ?
            WHERE event_id = ?
            """,
            (datetime.now(timezone.utc).isoformat(), event_id),
        )
        self.conn.commit()

    def get_webhook_event(self, event_id: str) -> Optional[sqlite3.Row]:
        cur = self.conn.cursor()
        return cur.execute(
            "SELECT * FROM stripe_webhook_events WHERE event_id = ?",
            (event_id,),
        ).fetchone()

    # ── Signals / Intelligence ─────────────────────────────────────────────────

    def _migrate_v6_signals_if_needed(self) -> None:
        if self._migration_applied("v6_signals"):
            return
        cur = self.conn.cursor()
        cur.executescript(
            """
            CREATE TABLE IF NOT EXISTS signal_targets (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                name TEXT NOT NULL,
                type TEXT NOT NULL DEFAULT 'competitor',
                keywords TEXT NOT NULL DEFAULT '[]',
                last_checked TEXT,
                is_active INTEGER NOT NULL DEFAULT 1
            );

            CREATE TABLE IF NOT EXISTS signal_alerts (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                target_id INTEGER NOT NULL,
                target_name TEXT NOT NULL,
                signal_type TEXT NOT NULL DEFAULT 'news',
                title TEXT NOT NULL,
                summary TEXT NOT NULL DEFAULT '',
                source_url TEXT NOT NULL DEFAULT '',
                source_label TEXT NOT NULL DEFAULT '',
                priority TEXT NOT NULL DEFAULT 'warm',
                is_read INTEGER NOT NULL DEFAULT 0,
                created_at TEXT NOT NULL
            );

            CREATE INDEX IF NOT EXISTS idx_signal_alerts_target ON signal_alerts(target_id);
            CREATE INDEX IF NOT EXISTS idx_signal_alerts_priority ON signal_alerts(priority);
            """
        )
        self.conn.commit()
        self._mark_migration("v6_signals")

    def _migrate_v7_email_briefs_if_needed(self) -> None:
        if self._migration_applied("v7_email_briefs"):
            return
        cur = self.conn.cursor()
        cur.executescript(
            """
            CREATE TABLE IF NOT EXISTS email_briefs (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                company_name TEXT NOT NULL,
                target_product TEXT NOT NULL DEFAULT '',
                goal TEXT NOT NULL DEFAULT '',
                pain_points TEXT NOT NULL DEFAULT '',
                additional_context TEXT NOT NULL DEFAULT '',
                tone TEXT NOT NULL DEFAULT 'professional',
                created_at TEXT NOT NULL
            );

            CREATE TABLE IF NOT EXISTS generated_emails (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                brief_id INTEGER NOT NULL,
                subject TEXT NOT NULL DEFAULT '',
                body TEXT NOT NULL DEFAULT '',
                reasoning TEXT NOT NULL DEFAULT '',
                lead_snapshot TEXT NOT NULL DEFAULT '',
                signal_snapshot TEXT NOT NULL DEFAULT '',
                model TEXT NOT NULL DEFAULT '',
                created_at TEXT NOT NULL,
                FOREIGN KEY(brief_id) REFERENCES email_briefs(id)
            );

            CREATE INDEX IF NOT EXISTS idx_generated_emails_brief ON generated_emails(brief_id);
            """
        )
        self.conn.commit()
        self._mark_migration("v7_email_briefs")

    # ── Signal Target CRUD ──────────────────────────────────────────────────────

    def insert_signal_target(self, target: SignalTarget) -> int:
        cur = self.conn.cursor()
        cur.execute(
            "INSERT INTO signal_targets(name, type, keywords, is_active) VALUES (?, ?, ?, ?)",
            (target.name, target.type, json.dumps(target.keywords), 1 if target.is_active else 0),
        )
        self.conn.commit()
        return int(cur.lastrowid)

    def list_signal_targets(self) -> list[sqlite3.Row]:
        cur = self.conn.cursor()
        return list(cur.execute("SELECT * FROM signal_targets ORDER BY id ASC"))

    def get_signal_target(self, target_id: int) -> Optional[sqlite3.Row]:
        cur = self.conn.cursor()
        return cur.execute("SELECT * FROM signal_targets WHERE id = ?", (target_id,)).fetchone()

    def update_signal_target_checked(self, target_id: int, last_checked: str) -> None:
        cur = self.conn.cursor()
        cur.execute("UPDATE signal_targets SET last_checked = ? WHERE id = ?", (last_checked, target_id))
        self.conn.commit()

    def delete_signal_target(self, target_id: int) -> None:
        cur = self.conn.cursor()
        cur.execute("DELETE FROM signal_targets WHERE id = ?", (target_id,))
        self.conn.commit()

    def set_signal_target_active(self, target_id: int, is_active: bool) -> None:
        cur = self.conn.cursor()
        cur.execute("UPDATE signal_targets SET is_active = ? WHERE id = ?", (1 if is_active else 0, target_id))
        self.conn.commit()

    # ── Signal Alert CRUD ──────────────────────────────────────────────────────

    def insert_signal_alerts(self, alerts: list[SignalAlert]) -> None:
        cur = self.conn.cursor()
        now = datetime.now(timezone.utc).isoformat()
        for a in alerts:
            import hashlib
            content_hash = hashlib.md5(f"{a.target_id}:{a.title}".encode()).hexdigest()
            existing = cur.execute(
                "SELECT 1 FROM signal_alerts WHERE target_id = ? AND content_hash = ?",
                (a.target_id, content_hash),
            ).fetchone()
            if existing:
                continue
            cur.execute(
                "INSERT INTO signal_alerts(target_id, target_name, signal_type, title, summary, source_url, source_label, priority, is_read, created_at, content_hash) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
                (a.target_id, a.target_name, a.signal_type, a.title, a.summary,
                 a.source_url, a.source_label, a.priority, 1 if a.is_read else 0, now, content_hash),
            )
        self.conn.commit()

    def list_signal_alerts(self, limit: int = 50) -> list[sqlite3.Row]:
        cur = self.conn.cursor()
        return list(cur.execute(
            """SELECT * FROM signal_alerts
               ORDER BY CASE priority WHEN 'hot' THEN 0 WHEN 'warm' THEN 1 ELSE 2 END,
                        created_at DESC
               LIMIT ?""",
            (limit,),
        ))

    def count_signal_alerts_by_priority(self) -> dict[str, int]:
        cur = self.conn.cursor()
        rows = cur.execute(
            "SELECT priority, COUNT(*) as cnt FROM signal_alerts GROUP BY priority"
        ).fetchall()
        return {str(r["priority"]): int(r["cnt"]) for r in rows}

    def mark_signal_alert_read(self, alert_id: int) -> None:
        cur = self.conn.cursor()
        cur.execute("UPDATE signal_alerts SET is_read = 1 WHERE id = ?", (alert_id,))
        self.conn.commit()

    def mark_all_signal_alerts_read(self) -> None:
        cur = self.conn.cursor()
        cur.execute("UPDATE signal_alerts SET is_read = 1")
        self.conn.commit()

    def search_signal_alerts_by_target(self, target_name: str, limit: int = 10) -> list[sqlite3.Row]:
        cur = self.conn.cursor()
        return list(cur.execute(
            "SELECT * FROM signal_alerts WHERE target_name = ? ORDER BY CASE priority WHEN 'hot' THEN 0 WHEN 'warm' THEN 1 ELSE 2 END, created_at DESC LIMIT ?",
            (target_name, limit),
        ))

    # ── Email Brief CRUD ───────────────────────────────────────────────────────

    def insert_email_brief(self, brief: EmailBrief) -> int:
        cur = self.conn.cursor()
        now = datetime.now(timezone.utc).isoformat()
        cur.execute(
            "INSERT INTO email_briefs(company_name, target_product, goal, pain_points, additional_context, tone, created_at) VALUES (?, ?, ?, ?, ?, ?, ?)",
            (brief.company_name, brief.target_product, brief.goal, brief.pain_points,
             brief.additional_context, brief.tone, now),
        )
        self.conn.commit()
        return int(cur.lastrowid)

    def get_email_brief(self, brief_id: int) -> Optional[sqlite3.Row]:
        cur = self.conn.cursor()
        return cur.execute("SELECT * FROM email_briefs WHERE id = ?", (brief_id,)).fetchone()

    def list_email_briefs(self, limit: int = 20) -> list[sqlite3.Row]:
        cur = self.conn.cursor()
        return list(cur.execute("SELECT * FROM email_briefs ORDER BY id DESC LIMIT ?", (limit,)))

    # ── Generated Email CRUD ───────────────────────────────────────────────────

    def insert_generated_email(self, email: GeneratedEmail) -> int:
        cur = self.conn.cursor()
        now = datetime.now(timezone.utc).isoformat()
        cur.execute(
            "INSERT INTO generated_emails(brief_id, subject, body, reasoning, lead_snapshot, signal_snapshot, model, created_at) VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
            (email.brief_id, email.subject, email.body, email.reasoning,
             email.lead_snapshot, email.signal_snapshot, email.model, now),
        )
        self.conn.commit()
        return int(cur.lastrowid)

    def get_generated_email(self, email_id: int) -> Optional[sqlite3.Row]:
        cur = self.conn.cursor()
        return cur.execute("SELECT * FROM generated_emails WHERE id = ?", (email_id,)).fetchone()

    def get_latest_generated_email(self, brief_id: int) -> Optional[sqlite3.Row]:
        cur = self.conn.cursor()
        return cur.execute(
            "SELECT * FROM generated_emails WHERE brief_id = ? ORDER BY id DESC LIMIT 1",
            (brief_id,),
        ).fetchone()

    # ── Async Jobs ────────────────────────────────────────────────────────────

    def _migrate_v8_async_jobs_if_needed(self) -> None:
        if self._migration_applied("v8_async_jobs"):
            return
        cur = self.conn.cursor()
        cur.executescript(
            """
            CREATE TABLE IF NOT EXISTS async_jobs (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                type TEXT NOT NULL,
                status TEXT NOT NULL DEFAULT 'pending',
                params_json TEXT NOT NULL DEFAULT '{}',
                result_json TEXT,
                error_message TEXT,
                created_at TEXT NOT NULL,
                updated_at TEXT,
                completed_at TEXT
            );
            CREATE INDEX IF NOT EXISTS idx_async_jobs_status ON async_jobs(status);
            CREATE INDEX IF NOT EXISTS idx_async_jobs_type ON async_jobs(type);
            """
        )
        self.conn.commit()
        self._mark_migration("v8_async_jobs")

    def _migrate_v9_lead_contacts_if_needed(self) -> None:
        """Add contact and company info fields to leads table."""
        if self._migration_applied("v9_lead_contacts"):
            return
        cur = self.conn.cursor()
        cols = self._table_columns("leads")

        # Contact fields
        if "contact_name" not in cols:
            cur.execute("ALTER TABLE leads ADD COLUMN contact_name TEXT DEFAULT ''")
        if "contact_title" not in cols:
            cur.execute("ALTER TABLE leads ADD COLUMN contact_title TEXT DEFAULT ''")
        if "email" not in cols:
            cur.execute("ALTER TABLE leads ADD COLUMN email TEXT DEFAULT ''")
        if "phone" not in cols:
            cur.execute("ALTER TABLE leads ADD COLUMN phone TEXT DEFAULT ''")
        if "linkedin" not in cols:
            cur.execute("ALTER TABLE leads ADD COLUMN linkedin TEXT DEFAULT ''")
        if "twitter" not in cols:
            cur.execute("ALTER TABLE leads ADD COLUMN twitter TEXT DEFAULT ''")

        # Company info fields
        if "country" not in cols:
            cur.execute("ALTER TABLE leads ADD COLUMN country TEXT DEFAULT ''")
        if "city" not in cols:
            cur.execute("ALTER TABLE leads ADD COLUMN city TEXT DEFAULT ''")
        if "address" not in cols:
            cur.execute("ALTER TABLE leads ADD COLUMN address TEXT DEFAULT ''")
        if "employee_size" not in cols:
            cur.execute("ALTER TABLE leads ADD COLUMN employee_size TEXT DEFAULT ''")
        if "revenue" not in cols:
            cur.execute("ALTER TABLE leads ADD COLUMN revenue TEXT DEFAULT ''")
        if "business_model" not in cols:
            cur.execute("ALTER TABLE leads ADD COLUMN business_model TEXT DEFAULT ''")
        if "founding_year" not in cols:
            cur.execute("ALTER TABLE leads ADD COLUMN founding_year TEXT DEFAULT ''")

        self.conn.commit()
        self._mark_migration("v9_lead_contacts")

    def _migrate_v10_signal_dedup_if_needed(self) -> None:
        if self._migration_applied("v10_signal_dedup"):
            return
        cur = self.conn.cursor()
        cols = self._table_columns("signal_alerts")
        if "content_hash" not in cols:
            cur.execute("ALTER TABLE signal_alerts ADD COLUMN content_hash TEXT DEFAULT ''")
            cur.execute("CREATE INDEX IF NOT EXISTS idx_signal_alerts_hash ON signal_alerts(target_id, content_hash)")
        self.conn.commit()
        self._mark_migration("v10_signal_dedup")

    def _migrate_v11_reply_actions_if_needed(self) -> None:
        if self._migration_applied("v11_reply_actions"):
            return
        cur = self.conn.cursor()
        cur.executescript("""
            CREATE TABLE IF NOT EXISTS reply_actions (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                reply_id INTEGER NOT NULL,
                lead_id INTEGER NOT NULL,
                campaign_id INTEGER NOT NULL,
                intent TEXT NOT NULL DEFAULT 'unknown',
                action TEXT NOT NULL DEFAULT 'wait',
                suggested_reply TEXT NOT NULL DEFAULT '',
                reason TEXT NOT NULL DEFAULT '',
                is_executed INTEGER NOT NULL DEFAULT 0,
                created_at TEXT NOT NULL
            );
            CREATE INDEX IF NOT EXISTS idx_reply_actions_campaign ON reply_actions(campaign_id);
        """)
        self.conn.commit()
        self._mark_migration("v11_reply_actions")

    def insert_reply_action(self, campaign_id: int, reply_id: int, lead_id: int,
                            intent: str, action: str, suggested_reply: str, reason: str) -> int:
        cur = self.conn.cursor()
        now = datetime.now(timezone.utc).isoformat()
        cur.execute(
            "INSERT INTO reply_actions(reply_id, lead_id, campaign_id, intent, action, suggested_reply, reason, created_at) VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
            (reply_id, lead_id, campaign_id, intent, action, suggested_reply, reason, now),
        )
        self.conn.commit()
        return int(cur.lastrowid)

    def list_reply_actions(self, campaign_id: int) -> list[sqlite3.Row]:
        cur = self.conn.cursor()
        return list(cur.execute(
            "SELECT ra.*, l.company FROM reply_actions ra LEFT JOIN leads l ON l.id = ra.lead_id WHERE ra.campaign_id = ? ORDER BY ra.id DESC",
            (campaign_id,),
        ))

    def mark_reply_action_executed(self, action_id: int) -> None:
        cur = self.conn.cursor()
        cur.execute("UPDATE reply_actions SET is_executed = 1 WHERE id = ?", (action_id,))
        self.conn.commit()

    def _migrate_v12_lead_source_if_needed(self) -> None:
        if self._migration_applied("v12_lead_source"):
            return
        cur = self.conn.cursor()
        cols = self._table_columns("leads")
        if "source" not in cols:
            cur.execute("ALTER TABLE leads ADD COLUMN source TEXT DEFAULT ''")
        self.conn.commit()
        self._mark_migration("v12_lead_source")

    def create_job(self, job_type: str, params: dict) -> int:
        """Create a new async job and return its ID."""
        cur = self.conn.cursor()
        now = datetime.now(timezone.utc).isoformat()
        cur.execute(
            "INSERT INTO async_jobs(type, status, params_json, created_at) VALUES (?, ?, ?, ?)",
            (job_type, "pending", json.dumps(params), now),
        )
        self.conn.commit()
        return int(cur.lastrowid)

    def get_job(self, job_id: int) -> Optional[sqlite3.Row]:
        return self.conn.execute("SELECT * FROM async_jobs WHERE id = ?", (job_id,)).fetchone()

    def update_job_status(self, job_id: int, status: str, result: dict = None, error: str = None) -> None:
        """Update job status to running/completed/failed."""
        cur = self.conn.cursor()
        now = datetime.now(timezone.utc).isoformat()
        completed_at = now if status in ("completed", "failed") else None
        result_json = json.dumps(result) if result is not None else None
        cur.execute(
            "UPDATE async_jobs SET status = ?, result_json = ?, error_message = ?, updated_at = ?, completed_at = ? WHERE id = ?",
            (status, result_json, error, now, completed_at, job_id),
        )
        self.conn.commit()

    def update_job_step(self, job_id: int, step: int, label: str, total: int = 0) -> None:
        """Update job progress step (for frontend display). Stores in result_json."""
        cur = self.conn.cursor()
        now = datetime.now(timezone.utc).isoformat()
        row = self.get_job(job_id)
        existing = json.loads(row["result_json"]) if row and row["result_json"] else {}
        existing["_step"] = step
        existing["_step_label"] = label
        existing["_step_total"] = total
        cur.execute(
            "UPDATE async_jobs SET result_json = ?, updated_at = ? WHERE id = ?",
            (json.dumps(existing), now, job_id),
        )
        self.conn.commit()

    def list_jobs(self, limit: int = 20) -> list[sqlite3.Row]:
        return list(self.conn.execute(
            "SELECT * FROM async_jobs ORDER BY id DESC LIMIT ?",
            (limit,),
        ))

    # ── Users / Auth / RBAC ─────────────────────────────────────────────────

    ROLES = ("super_admin", "admin", "manager", "sales", "viewer")

    PERMISSIONS = {
        "super_admin": {"*"},
        "admin": {
            "dashboard.view", "accounts.view", "accounts.edit",
            "leads.view", "leads.import", "leads.delete",
            "campaigns.view", "campaigns.create", "campaigns.edit", "campaigns.generate",
            "drafts.view", "drafts.edit", "drafts.approve",
            "signals.view", "signals.scan", "signals.manage",
            "email.view", "email.generate",
            "stats.view",
            "users.view", "users.create", "users.edit",
        },
        "manager": {
            "dashboard.view",
            "leads.view", "leads.import",
            "campaigns.view", "campaigns.create", "campaigns.edit", "campaigns.generate",
            "drafts.view", "drafts.edit", "drafts.approve",
            "signals.view", "signals.scan", "signals.manage",
            "email.view", "email.generate",
            "stats.view",
        },
        "sales": {
            "dashboard.view",
            "leads.view", "leads.import",
            "campaigns.view",
            "drafts.view", "drafts.edit",
            "signals.view",
            "email.view", "email.generate",
            "stats.view",
        },
        "viewer": {
            "dashboard.view",
            "leads.view",
            "campaigns.view",
            "drafts.view",
            "signals.view",
            "stats.view",
        },
    }

    @classmethod
    def role_has_permission(cls, role: str, permission: str) -> bool:
        perms = cls.PERMISSIONS.get(role, set())
        return "*" in perms or permission in perms

    @classmethod
    def role_display_name(cls, role: str) -> str:
        names = {
            "super_admin": "超级管理员",
            "admin": "管理员",
            "manager": "销售经理",
            "sales": "销售代表",
            "viewer": "观察者",
        }
        return names.get(role, role)

    def _migrate_v11_users_if_needed(self) -> None:
        if self._migration_applied("v11_users"):
            return
        cur = self.conn.cursor()
        cur.executescript("""
            CREATE TABLE IF NOT EXISTS users (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                username TEXT NOT NULL UNIQUE,
                password_hash TEXT NOT NULL,
                display_name TEXT NOT NULL DEFAULT '',
                role TEXT NOT NULL DEFAULT 'sales',
                is_active INTEGER NOT NULL DEFAULT 1,
                created_at TEXT NOT NULL
            );
            CREATE UNIQUE INDEX IF NOT EXISTS idx_users_username ON users(username);
        """)
        self.conn.commit()
        self._mark_migration("v11_users")

    def _migrate_v13_users_active_if_needed(self) -> None:
        if self._migration_applied("v13_users_active"):
            return
        cols = self._table_columns("users")
        cur = self.conn.cursor()
        if "is_active" not in cols:
            cur.execute("ALTER TABLE users ADD COLUMN is_active INTEGER NOT NULL DEFAULT 1")
        self.conn.commit()
        self._mark_migration("v13_users_active")

    @staticmethod
    def _hash_password(password: str) -> str:
        import hashlib, secrets
        salt = secrets.token_hex(16)
        h = hashlib.sha256((salt + password).encode()).hexdigest()
        return f"{salt}:{h}"

    @staticmethod
    def _verify_password(password: str, stored: str) -> bool:
        import hashlib
        if ":" not in stored:
            return False
        salt, h = stored.split(":", 1)
        return hashlib.sha256((salt + password).encode()).hexdigest() == h

    def create_user(self, username: str, password: str, display_name: str = "", role: str = "sales") -> int:
        cur = self.conn.cursor()
        now = datetime.now(timezone.utc).isoformat()
        cur.execute(
            "INSERT INTO users(username, password_hash, display_name, role, is_active, created_at) VALUES (?, ?, ?, ?, 1, ?)",
            (username, self._hash_password(password), display_name or username, role, now),
        )
        self.conn.commit()
        return int(cur.lastrowid)

    def update_user_role(self, user_id: int, role: str) -> None:
        cur = self.conn.cursor()
        cur.execute("UPDATE users SET role = ? WHERE id = ?", (role, user_id))
        self.conn.commit()

    def update_user_active(self, user_id: int, is_active: bool) -> None:
        cur = self.conn.cursor()
        cur.execute("UPDATE users SET is_active = ? WHERE id = ?", (1 if is_active else 0, user_id))
        self.conn.commit()

    def update_user_password(self, user_id: int, new_password: str) -> None:
        cur = self.conn.cursor()
        cur.execute("UPDATE users SET password_hash = ? WHERE id = ?", (self._hash_password(new_password), user_id))
        self.conn.commit()

    def get_user_by_username(self, username: str) -> Optional[sqlite3.Row]:
        return self.conn.execute("SELECT * FROM users WHERE username = ?", (username,)).fetchone()

    def get_user(self, user_id: int) -> Optional[sqlite3.Row]:
        return self.conn.execute("SELECT * FROM users WHERE id = ?", (user_id,)).fetchone()

    def list_users(self) -> list[sqlite3.Row]:
        return list(self.conn.execute("SELECT id, username, display_name, role, is_active, created_at FROM users ORDER BY id ASC"))

    def user_count(self) -> int:
        return self.conn.execute("SELECT COUNT(*) AS c FROM users").fetchone()["c"]

    def ensure_admin_exists(self) -> None:
        if self.user_count() == 0:
            self.create_user("admin", "admin123", "管理员", "super_admin")

    # ── Conversations / Chat History ──────────────────────────────────────────

    def _migrate_v14_conversations_if_needed(self) -> None:
        if self._migration_applied("v14_conversations"):
            return
        cur = self.conn.cursor()
        cur.executescript("""
            CREATE TABLE IF NOT EXISTS conversations (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                user_id INTEGER NOT NULL,
                title TEXT NOT NULL DEFAULT '新对话',
                created_at TEXT NOT NULL,
                updated_at TEXT NOT NULL
            );
            CREATE TABLE IF NOT EXISTS chat_messages (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                conversation_id INTEGER NOT NULL,
                role TEXT NOT NULL,
                content TEXT NOT NULL DEFAULT '',
                steps_json TEXT,
                created_at TEXT NOT NULL,
                FOREIGN KEY(conversation_id) REFERENCES conversations(id)
            );
            CREATE INDEX IF NOT EXISTS idx_chat_messages_conv ON chat_messages(conversation_id);
        """)
        self.conn.commit()
        self._mark_migration("v14_conversations")

    def create_conversation(self, user_id: int, title: str = "新对话") -> int:
        cur = self.conn.cursor()
        now = datetime.now(timezone.utc).isoformat()
        cur.execute("INSERT INTO conversations(user_id, title, created_at, updated_at) VALUES (?,?,?,?)",
                    (user_id, title, now, now))
        self.conn.commit()
        return int(cur.lastrowid)

    def list_conversations(self, user_id: int, limit: int = 30) -> list[sqlite3.Row]:
        return list(self.conn.execute(
            "SELECT * FROM conversations WHERE user_id = ? ORDER BY updated_at DESC LIMIT ?",
            (user_id, limit)))

    def get_conversation(self, conv_id: int) -> Optional[sqlite3.Row]:
        return self.conn.execute("SELECT * FROM conversations WHERE id = ?", (conv_id,)).fetchone()

    def update_conversation_title(self, conv_id: int, title: str) -> None:
        now = datetime.now(timezone.utc).isoformat()
        self.conn.execute("UPDATE conversations SET title = ?, updated_at = ? WHERE id = ?", (title, now, conv_id))
        self.conn.commit()

    def delete_conversation(self, conv_id: int) -> None:
        cur = self.conn.cursor()
        cur.execute("DELETE FROM chat_messages WHERE conversation_id = ?", (conv_id,))
        cur.execute("DELETE FROM conversations WHERE id = ?", (conv_id,))
        self.conn.commit()

    def add_chat_message(self, conv_id: int, role: str, content: str, steps_json: str = None) -> int:
        cur = self.conn.cursor()
        now = datetime.now(timezone.utc).isoformat()
        cur.execute("INSERT INTO chat_messages(conversation_id, role, content, steps_json, created_at) VALUES (?,?,?,?,?)",
                    (conv_id, role, content, steps_json, now))
        self.conn.execute("UPDATE conversations SET updated_at = ? WHERE id = ?", (now, conv_id))
        self.conn.commit()
        return int(cur.lastrowid)

    def list_chat_messages(self, conv_id: int) -> list[sqlite3.Row]:
        return list(self.conn.execute(
            "SELECT * FROM chat_messages WHERE conversation_id = ? ORDER BY id ASC", (conv_id,)))

    def conversation_owner(self, conv_id: int) -> Optional[int]:
        row = self.get_conversation(conv_id)
        return int(row["user_id"]) if row else None

    # ── v15: Campaign-Leads Association ─────────────────────────────────────

    def _migrate_v15_campaign_leads_if_needed(self) -> None:
        if self._migration_applied("v15_campaign_leads"):
            return
        cur = self.conn.cursor()
        cur.executescript("""
            CREATE TABLE IF NOT EXISTS campaign_leads (
                campaign_id INTEGER NOT NULL,
                lead_id INTEGER NOT NULL,
                PRIMARY KEY (campaign_id, lead_id),
                FOREIGN KEY(campaign_id) REFERENCES campaigns(id),
                FOREIGN KEY(lead_id) REFERENCES leads(id)
            );
        """)
        self.conn.commit()
        self._mark_migration("v15_campaign_leads")

    def link_leads_to_campaign(self, campaign_id: int, lead_ids: list[int]) -> int:
        cur = self.conn.cursor()
        count = 0
        for lid in lead_ids:
            cur.execute("INSERT OR IGNORE INTO campaign_leads(campaign_id, lead_id) VALUES (?,?)",
                        (campaign_id, lid))
            count += cur.rowcount
        self.conn.commit()
        return count

    def list_campaign_lead_ids(self, campaign_id: int) -> list[int]:
        rows = self.conn.execute(
            "SELECT lead_id FROM campaign_leads WHERE campaign_id = ?", (campaign_id,)).fetchall()
        return [int(r["lead_id"]) for r in rows]

    def list_campaign_leads(self, campaign_id: int) -> list[sqlite3.Row]:
        return list(self.conn.execute(
            "SELECT l.* FROM leads l JOIN campaign_leads cl ON cl.lead_id = l.id WHERE cl.campaign_id = ? ORDER BY l.id",
            (campaign_id,)))

    def count_campaign_leads(self, campaign_id: int) -> int:
        return int(self.conn.execute(
            "SELECT COUNT(*) AS c FROM campaign_leads WHERE campaign_id = ?",
            (campaign_id,)).fetchone()["c"])

    # ── v16: Campaign Status ───────────────────────────────────────────────

    def _migrate_v16_campaign_status_if_needed(self) -> None:
        if self._migration_applied("v16_campaign_status"):
            return
        cols = self._table_columns("campaigns")
        if "status" not in cols:
            self.conn.execute("ALTER TABLE campaigns ADD COLUMN status TEXT NOT NULL DEFAULT 'planning'")
        self.conn.commit()
        self._mark_migration("v16_campaign_status")

    def update_campaign_status(self, campaign_id: int, status: str) -> None:
        allowed = {"planning", "active", "paused", "completed", "archived"}
        if status not in allowed:
            raise ValueError(f"Invalid campaign status: {status}")
        self.conn.execute("UPDATE campaigns SET status = ? WHERE id = ?", (status, campaign_id))
        self.conn.commit()

    def get_campaign(self, campaign_id: int) -> Optional[sqlite3.Row]:
        return self.conn.execute("SELECT * FROM campaigns WHERE id = ?", (campaign_id,)).fetchone()

    # ── v17: User Lockout ──────────────────────────────────────────────────

    def _migrate_v17_user_lockout_if_needed(self) -> None:
        if self._migration_applied("v17_user_lockout"):
            return
        cols = self._table_columns("users")
        cur = self.conn.cursor()
        if "failed_attempts" not in cols:
            cur.execute("ALTER TABLE users ADD COLUMN failed_attempts INTEGER NOT NULL DEFAULT 0")
        if "locked_until" not in cols:
            cur.execute("ALTER TABLE users ADD COLUMN locked_until TEXT")
        if "must_change_password" not in cols:
            cur.execute("ALTER TABLE users ADD COLUMN must_change_password INTEGER NOT NULL DEFAULT 0")
        self.conn.commit()
        self._mark_migration("v17_user_lockout")

    def increment_failed_attempts(self, user_id: int) -> int:
        self.conn.execute("UPDATE users SET failed_attempts = failed_attempts + 1 WHERE id = ?", (user_id,))
        self.conn.commit()
        row = self.get_user(user_id)
        return int(row["failed_attempts"]) if row else 0

    def lock_user_until(self, user_id: int, until_iso: str) -> None:
        self.conn.execute("UPDATE users SET locked_until = ? WHERE id = ?", (until_iso, user_id))
        self.conn.commit()

    def reset_failed_attempts(self, user_id: int) -> None:
        self.conn.execute("UPDATE users SET failed_attempts = 0, locked_until = NULL WHERE id = ?", (user_id,))
        self.conn.commit()

    def is_user_locked(self, user_id: int) -> bool:
        row = self.get_user(user_id)
        if not row or not row["locked_until"]:
            return False
        locked_until = row["locked_until"]
        return datetime.now(timezone.utc).isoformat() < locked_until

    def authenticate_user(self, username: str, password: str) -> Optional[sqlite3.Row]:
        user = self.get_user_by_username(username)
        if not user:
            return None
        if not user["is_active"]:
            return None
        if self.is_user_locked(int(user["id"])):
            return None
        if self._verify_password(password, user["password_hash"]):
            self.reset_failed_attempts(int(user["id"]))
            return user
        return None

    # ── v18: Lead Enrichments ──────────────────────────────────────────────

    def _migrate_v18_lead_enrichments_if_needed(self) -> None:
        if self._migration_applied("v18_lead_enrichments"):
            return
        self.conn.executescript("""
            CREATE TABLE IF NOT EXISTS lead_enrichments (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                lead_id INTEGER NOT NULL UNIQUE,
                company_size TEXT DEFAULT '',
                financing_stage TEXT DEFAULT '',
                location TEXT DEFAULT '',
                business_description TEXT DEFAULT '',
                employee_growth TEXT DEFAULT '',
                recent_news TEXT DEFAULT '',
                tags TEXT DEFAULT '[]',
                enrichment_source TEXT DEFAULT '',
                enriched_at TEXT,
                FOREIGN KEY(lead_id) REFERENCES leads(id)
            );
        """)
        self.conn.commit()
        self._mark_migration("v18_lead_enrichments")

    def upsert_lead_enrichment(self, lead_id: int, data: dict) -> None:
        now = datetime.now(timezone.utc).isoformat()
        import json as _json
        tags_json = _json.dumps(data.get("tags", []), ensure_ascii=False)
        self.conn.execute("""
            INSERT INTO lead_enrichments(lead_id, company_size, financing_stage, location,
                business_description, employee_growth, recent_news, tags, enrichment_source, enriched_at)
            VALUES (?,?,?,?,?,?,?,?,?,?)
            ON CONFLICT(lead_id) DO UPDATE SET
                company_size=excluded.company_size, financing_stage=excluded.financing_stage,
                location=excluded.location, business_description=excluded.business_description,
                employee_growth=excluded.employee_growth, recent_news=excluded.recent_news,
                tags=excluded.tags, enrichment_source=excluded.enrichment_source, enriched_at=excluded.enriched_at
        """, (lead_id, data.get("company_size", ""), data.get("financing_stage", ""),
              data.get("location", ""), data.get("business_description", ""),
              data.get("employee_growth", ""), data.get("recent_news", ""),
              tags_json, data.get("enrichment_source", ""), now))
        self.conn.commit()

    def get_lead_enrichment(self, lead_id: int) -> Optional[sqlite3.Row]:
        return self.conn.execute("SELECT * FROM lead_enrichments WHERE lead_id = ?", (lead_id,)).fetchone()

    # ── v19: Draft Audit Logs ──────────────────────────────────────────────

    def _migrate_v19_draft_audit_logs_if_needed(self) -> None:
        if self._migration_applied("v19_draft_audit_logs"):
            return
        self.conn.executescript("""
            CREATE TABLE IF NOT EXISTS draft_audit_logs (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                draft_id INTEGER NOT NULL,
                user_id INTEGER,
                action TEXT NOT NULL,
                comment TEXT DEFAULT '',
                created_at TEXT NOT NULL,
                FOREIGN KEY(draft_id) REFERENCES drafts(id)
            );
            CREATE INDEX IF NOT EXISTS idx_draft_audit_draft ON draft_audit_logs(draft_id);
        """)
        self.conn.commit()
        self._mark_migration("v19_draft_audit_logs")

    def insert_draft_audit_log(self, draft_id: int, user_id: Optional[int], action: str, comment: str = "") -> int:
        cur = self.conn.cursor()
        now = datetime.now(timezone.utc).isoformat()
        cur.execute("INSERT INTO draft_audit_logs(draft_id, user_id, action, comment, created_at) VALUES (?,?,?,?,?)",
                    (draft_id, user_id, action, comment, now))
        self.conn.commit()
        return int(cur.lastrowid)

    def list_draft_audit_logs(self, draft_id: int) -> list[sqlite3.Row]:
        return list(self.conn.execute(
            "SELECT * FROM draft_audit_logs WHERE draft_id = ? ORDER BY id ASC", (draft_id,)))

    # ── v20: Email Brief Lead FK ───────────────────────────────────────────

    def _migrate_v20_email_brief_lead_if_needed(self) -> None:
        if self._migration_applied("v20_email_brief_lead"):
            return
        cols = self._table_columns("email_briefs")
        if "lead_id" not in cols:
            self.conn.execute("ALTER TABLE email_briefs ADD COLUMN lead_id INTEGER")
        self.conn.commit()
        self._mark_migration("v20_email_brief_lead")

    # ── Cascade Delete Lead ────────────────────────────────────────────────

    def delete_lead(self, lead_id: int) -> None:
        cur = self.conn.cursor()
        cur.execute("DELETE FROM lead_suppressions WHERE lead_id = ?", (lead_id,))
        cur.execute("DELETE FROM lead_enrichments WHERE lead_id = ?", (lead_id,))
        cur.execute("DELETE FROM campaign_leads WHERE lead_id = ?", (lead_id,))
        cur.execute("DELETE FROM reply_actions WHERE lead_id = ?", (lead_id,))
        cur.execute("DELETE FROM replies WHERE lead_id = ?", (lead_id,))
        cur.execute("DELETE FROM drafts WHERE lead_id = ?", (lead_id,))
        cur.execute("DELETE FROM leads WHERE id = ?", (lead_id,))
        self.conn.commit()

    # ── Unsuppress Lead ────────────────────────────────────────────────────

    def unsuppress_lead(self, lead_id: int) -> None:
        self.conn.execute("DELETE FROM lead_suppressions WHERE lead_id = ?", (lead_id,))
        self.conn.commit()

    # ── Reply Action Idempotency ───────────────────────────────────────────

    def has_reply_action(self, reply_id: int) -> bool:
        row = self.conn.execute("SELECT 1 FROM reply_actions WHERE reply_id = ?", (reply_id,)).fetchone()
        return row is not None

    # ── Signal Target Edit/Toggle ──────────────────────────────────────────

    def update_signal_target(self, target_id: int, name: str, keywords: list[str], target_type: str) -> None:
        import json as _json
        self.conn.execute(
            "UPDATE signal_targets SET name = ?, keywords = ?, type = ? WHERE id = ?",
            (name, _json.dumps(keywords, ensure_ascii=False), target_type, target_id))
        self.conn.commit()

    def delete_signal_alert(self, alert_id: int) -> None:
        self.conn.execute("DELETE FROM signal_alerts WHERE id = ?", (alert_id,))
        self.conn.commit()

    # ── Clean Old Jobs ─────────────────────────────────────────────────────

    def cleanup_old_jobs(self, days: int = 30) -> int:
        from datetime import timedelta
        cutoff = (datetime.now(timezone.utc) - timedelta(days=days)).isoformat()
        cur = self.conn.cursor()
        cur.execute("DELETE FROM async_jobs WHERE status IN ('completed','failed') AND created_at < ?", (cutoff,))
        self.conn.commit()
        return cur.rowcount

    # ── v21: Email Send Log ────────────────────────────────────────────────

    def _migrate_v21_email_send_log_if_needed(self) -> None:
        if self._migration_applied("v21_email_send_log"):
            return
        self.conn.executescript("""
            CREATE TABLE IF NOT EXISTS email_send_batches (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                campaign_id INTEGER NOT NULL,
                send_type TEXT NOT NULL DEFAULT 'first_touch',
                total_count INTEGER NOT NULL DEFAULT 0,
                sent_count INTEGER NOT NULL DEFAULT 0,
                failed_count INTEGER NOT NULL DEFAULT 0,
                skipped_count INTEGER NOT NULL DEFAULT 0,
                status TEXT NOT NULL DEFAULT 'pending',
                created_by INTEGER,
                created_at TEXT NOT NULL,
                completed_at TEXT,
                FOREIGN KEY(campaign_id) REFERENCES campaigns(id)
            );
            CREATE TABLE IF NOT EXISTS email_send_logs (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                batch_id INTEGER NOT NULL,
                draft_id INTEGER NOT NULL,
                lead_id INTEGER NOT NULL,
                to_email TEXT NOT NULL,
                to_name TEXT NOT NULL DEFAULT '',
                subject TEXT NOT NULL,
                body TEXT NOT NULL,
                send_type TEXT NOT NULL DEFAULT 'first_touch',
                status TEXT NOT NULL DEFAULT 'pending',
                error_message TEXT,
                sent_at TEXT,
                created_at TEXT NOT NULL,
                FOREIGN KEY(batch_id) REFERENCES email_send_batches(id),
                FOREIGN KEY(draft_id) REFERENCES drafts(id),
                FOREIGN KEY(lead_id) REFERENCES leads(id)
            );
            CREATE INDEX IF NOT EXISTS idx_send_logs_batch ON email_send_logs(batch_id);
            CREATE INDEX IF NOT EXISTS idx_send_logs_status ON email_send_logs(status);
            CREATE INDEX IF NOT EXISTS idx_send_batches_campaign ON email_send_batches(campaign_id);
        """)
        self.conn.commit()
        self._mark_migration("v21_email_send_log")

    def create_send_batch(self, campaign_id: int, send_type: str, total_count: int,
                          created_by: Optional[int] = None) -> int:
        cur = self.conn.cursor()
        now = datetime.now(timezone.utc).isoformat()
        cur.execute(
            "INSERT INTO email_send_batches(campaign_id, send_type, total_count, status, created_by, created_at) VALUES (?,?,?,?,?,?)",
            (campaign_id, send_type, total_count, "pending", created_by, now))
        self.conn.commit()
        return int(cur.lastrowid)

    def insert_send_log(self, batch_id: int, draft_id: int, lead_id: int,
                        to_email: str, to_name: str, subject: str, body: str,
                        send_type: str = "first_touch") -> int:
        cur = self.conn.cursor()
        now = datetime.now(timezone.utc).isoformat()
        cur.execute(
            """INSERT INTO email_send_logs(batch_id, draft_id, lead_id, to_email, to_name,
               subject, body, send_type, status, created_at)
            VALUES (?,?,?,?,?,?,?,?,?,?)""",
            (batch_id, draft_id, lead_id, to_email, to_name, subject, body, send_type, "pending", now))
        self.conn.commit()
        return int(cur.lastrowid)

    def mark_send_log_sent(self, log_id: int) -> None:
        now = datetime.now(timezone.utc).isoformat()
        self.conn.execute(
            "UPDATE email_send_logs SET status = 'sent', sent_at = ? WHERE id = ?", (now, log_id))
        self.conn.commit()

    def mark_send_log_failed(self, log_id: int, error: str) -> None:
        now = datetime.now(timezone.utc).isoformat()
        self.conn.execute(
            "UPDATE email_send_logs SET status = 'failed', error_message = ?, sent_at = ? WHERE id = ?",
            (error[:500], now, log_id))
        self.conn.commit()

    def mark_send_log_skipped(self, log_id: int, reason: str) -> None:
        self.conn.execute(
            "UPDATE email_send_logs SET status = 'skipped', error_message = ? WHERE id = ?",
            (reason[:200], log_id))
        self.conn.commit()

    def update_send_batch_progress(self, batch_id: int) -> dict:
        row = self.conn.execute("""
            SELECT COUNT(*) AS total,
                SUM(CASE WHEN status='sent' THEN 1 ELSE 0 END) AS sent,
                SUM(CASE WHEN status='failed' THEN 1 ELSE 0 END) AS failed,
                SUM(CASE WHEN status='skipped' THEN 1 ELSE 0 END) AS skipped
            FROM email_send_logs WHERE batch_id = ?
        """, (batch_id,)).fetchone()
        total, sent, failed, skipped = int(row["total"]), int(row["sent"]), int(row["failed"]), int(row["skipped"])
        done = sent + failed + skipped
        status = "completed" if done >= total else "sending"
        now = datetime.now(timezone.utc).isoformat()
        self.conn.execute(
            "UPDATE email_send_batches SET sent_count=?, failed_count=?, skipped_count=?, status=?, completed_at=? WHERE id=?",
            (sent, failed, skipped, status, now if done >= total else None, batch_id))
        self.conn.commit()
        return {"total": total, "sent": sent, "failed": failed, "skipped": skipped, "status": status}

    def get_send_batch(self, batch_id: int) -> Optional[sqlite3.Row]:
        return self.conn.execute("SELECT * FROM email_send_batches WHERE id = ?", (batch_id,)).fetchone()

    def list_send_batches(self, campaign_id: int) -> list[sqlite3.Row]:
        return list(self.conn.execute(
            "SELECT * FROM email_send_batches WHERE campaign_id = ? ORDER BY id DESC", (campaign_id,)))

    def list_send_logs(self, batch_id: int) -> list[sqlite3.Row]:
        return list(self.conn.execute(
            "SELECT * FROM email_send_logs WHERE batch_id = ? ORDER BY id ASC", (batch_id,)))

    def list_pending_send_logs(self, batch_id: int) -> list[sqlite3.Row]:
        return list(self.conn.execute(
            "SELECT * FROM email_send_logs WHERE batch_id = ? AND status = 'pending' ORDER BY id ASC",
            (batch_id,)))

    # ── v22: Scheduled Tasks ───────────────────────────────────────────────

    def _migrate_v22_scheduled_tasks_if_needed(self) -> None:
        if self._migration_applied("v22_scheduled_tasks"):
            return
        self.conn.executescript("""
            CREATE TABLE IF NOT EXISTS scheduled_tasks (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                name TEXT NOT NULL,
                task_type TEXT NOT NULL,
                params_json TEXT NOT NULL DEFAULT '{}',
                cron_expr TEXT NOT NULL DEFAULT '',
                interval_minutes INTEGER NOT NULL DEFAULT 0,
                is_enabled INTEGER NOT NULL DEFAULT 1,
                last_run_at TEXT,
                next_run_at TEXT,
                last_status TEXT,
                last_error TEXT,
                total_runs INTEGER NOT NULL DEFAULT 0,
                created_by INTEGER,
                created_at TEXT NOT NULL,
                updated_at TEXT NOT NULL
            );
        """)
        self.conn.commit()
        self._mark_migration("v22_scheduled_tasks")

    def create_scheduled_task(self, name: str, task_type: str, params: dict,
                              interval_minutes: int, next_run_at: str,
                              created_by: Optional[int] = None) -> int:
        cur = self.conn.cursor()
        now = datetime.now(timezone.utc).isoformat()
        import json as _json
        cur.execute(
            """INSERT INTO scheduled_tasks(name, task_type, params_json, interval_minutes,
               is_enabled, next_run_at, created_by, created_at, updated_at)
            VALUES (?,?,?,?,1,?,?,?,?)""",
            (name, task_type, _json.dumps(params, ensure_ascii=False),
             interval_minutes, next_run_at, created_by, now, now))
        self.conn.commit()
        return int(cur.lastrowid)

    def list_scheduled_tasks(self) -> list[sqlite3.Row]:
        return list(self.conn.execute(
            "SELECT * FROM scheduled_tasks ORDER BY id DESC"))

    def get_scheduled_task(self, task_id: int) -> Optional[sqlite3.Row]:
        return self.conn.execute(
            "SELECT * FROM scheduled_tasks WHERE id = ?", (task_id,)).fetchone()

    def update_scheduled_task(self, task_id: int, name: str, params: dict,
                              interval_minutes: int) -> None:
        import json as _json
        now = datetime.now(timezone.utc).isoformat()
        self.conn.execute(
            "UPDATE scheduled_tasks SET name=?, params_json=?, interval_minutes=?, updated_at=? WHERE id=?",
            (name, _json.dumps(params, ensure_ascii=False), interval_minutes, now, task_id))
        self.conn.commit()

    def toggle_scheduled_task(self, task_id: int) -> bool:
        row = self.get_scheduled_task(task_id)
        if not row:
            return False
        new_val = 0 if row["is_enabled"] else 1
        now = datetime.now(timezone.utc).isoformat()
        self.conn.execute(
            "UPDATE scheduled_tasks SET is_enabled=?, updated_at=? WHERE id=?",
            (new_val, now, task_id))
        self.conn.commit()
        return bool(new_val)

    def delete_scheduled_task(self, task_id: int) -> None:
        self.conn.execute("DELETE FROM scheduled_tasks WHERE id = ?", (task_id,))
        self.conn.commit()

    def list_due_tasks(self) -> list[sqlite3.Row]:
        now = datetime.now(timezone.utc).isoformat()
        return list(self.conn.execute(
            "SELECT * FROM scheduled_tasks WHERE is_enabled = 1 AND next_run_at <= ? ORDER BY next_run_at ASC",
            (now,)))

    def mark_task_started(self, task_id: int) -> None:
        now = datetime.now(timezone.utc).isoformat()
        self.conn.execute(
            "UPDATE scheduled_tasks SET last_run_at=?, last_status='running', updated_at=? WHERE id=?",
            (now, now, task_id))
        self.conn.commit()

    def mark_task_completed(self, task_id: int, next_run_at: str) -> None:
        now = datetime.now(timezone.utc).isoformat()
        self.conn.execute(
            """UPDATE scheduled_tasks SET last_status='success', last_error=NULL,
               next_run_at=?, total_runs=total_runs+1, updated_at=? WHERE id=?""",
            (next_run_at, now, task_id))
        self.conn.commit()

    def mark_task_failed(self, task_id: int, error: str, next_run_at: str) -> None:
        now = datetime.now(timezone.utc).isoformat()
        self.conn.execute(
            """UPDATE scheduled_tasks SET last_status='failed', last_error=?,
               next_run_at=?, total_runs=total_runs+1, updated_at=? WHERE id=?""",
            (error[:500], next_run_at, now, task_id))
        self.conn.commit()

    # ── v23: Email Accounts (QQ / Gmail / Custom SMTP) ─────────────────────

    PROVIDER_PRESETS = {
        "qq": {"label": "QQ邮箱", "smtp_host": "smtp.qq.com", "smtp_port": 465, "use_ssl": True, "use_tls": False,
               "help": "请在 QQ邮箱 → 设置 → 账户 → POP3/SMTP服务 中开启并获取授权码"},
        "gmail": {"label": "Gmail", "smtp_host": "smtp.gmail.com", "smtp_port": 587, "use_ssl": False, "use_tls": True,
                  "help": "请在 Google账户 → 安全性 → 两步验证 → 应用专用密码 中生成密码"},
        "outlook": {"label": "Outlook/Hotmail", "smtp_host": "smtp-mail.outlook.com", "smtp_port": 587, "use_ssl": False, "use_tls": True,
                    "help": "使用 Outlook 账户密码或应用密码"},
        "163": {"label": "网易163邮箱", "smtp_host": "smtp.163.com", "smtp_port": 465, "use_ssl": True, "use_tls": False,
                "help": "请在 163邮箱 → 设置 → POP3/SMTP 中开启并获取授权码"},
        "custom": {"label": "自定义SMTP", "smtp_host": "", "smtp_port": 587, "use_ssl": False, "use_tls": True,
                   "help": "手动填写 SMTP 服务器信息"},
    }

    def _migrate_v23_email_accounts_if_needed(self) -> None:
        if self._migration_applied("v23_email_accounts"):
            return
        self.conn.executescript("""
            CREATE TABLE IF NOT EXISTS email_accounts (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                user_id INTEGER NOT NULL,
                provider TEXT NOT NULL DEFAULT 'custom',
                label TEXT NOT NULL DEFAULT '',
                email_address TEXT NOT NULL,
                smtp_host TEXT NOT NULL,
                smtp_port INTEGER NOT NULL DEFAULT 587,
                smtp_user TEXT NOT NULL,
                smtp_password TEXT NOT NULL,
                use_ssl INTEGER NOT NULL DEFAULT 0,
                use_tls INTEGER NOT NULL DEFAULT 1,
                from_name TEXT NOT NULL DEFAULT '',
                is_verified INTEGER NOT NULL DEFAULT 0,
                is_default INTEGER NOT NULL DEFAULT 0,
                last_used_at TEXT,
                created_at TEXT NOT NULL,
                FOREIGN KEY(user_id) REFERENCES users(id)
            );
            CREATE INDEX IF NOT EXISTS idx_email_accounts_user ON email_accounts(user_id);
        """)
        self.conn.commit()
        self._mark_migration("v23_email_accounts")

    def create_email_account(self, user_id: int, provider: str, email_address: str,
                              smtp_host: str, smtp_port: int, smtp_user: str, smtp_password: str,
                              use_ssl: bool, use_tls: bool, from_name: str = "", label: str = "") -> int:
        cur = self.conn.cursor()
        now = datetime.now(timezone.utc).isoformat()
        cur.execute(
            """INSERT INTO email_accounts(user_id, provider, label, email_address,
               smtp_host, smtp_port, smtp_user, smtp_password,
               use_ssl, use_tls, from_name, is_verified, created_at)
            VALUES (?,?,?,?,?,?,?,?,?,?,?,0,?)""",
            (user_id, provider, label or email_address, email_address,
             smtp_host, smtp_port, smtp_user, smtp_password,
             1 if use_ssl else 0, 1 if use_tls else 0, from_name or "", now))
        self.conn.commit()
        return int(cur.lastrowid)

    def list_email_accounts(self, user_id: Optional[int] = None) -> list[sqlite3.Row]:
        if user_id is not None:
            return list(self.conn.execute(
                "SELECT * FROM email_accounts WHERE user_id = ? ORDER BY is_default DESC, id DESC",
                (user_id,)))
        return list(self.conn.execute("SELECT * FROM email_accounts ORDER BY id DESC"))

    def get_email_account(self, account_id: int) -> Optional[sqlite3.Row]:
        return self.conn.execute("SELECT * FROM email_accounts WHERE id = ?", (account_id,)).fetchone()

    def mark_email_account_verified(self, account_id: int) -> None:
        self.conn.execute("UPDATE email_accounts SET is_verified = 1 WHERE id = ?", (account_id,))
        self.conn.commit()

    def set_default_email_account(self, user_id: int, account_id: int) -> None:
        self.conn.execute("UPDATE email_accounts SET is_default = 0 WHERE user_id = ?", (user_id,))
        self.conn.execute("UPDATE email_accounts SET is_default = 1 WHERE id = ? AND user_id = ?",
                          (account_id, user_id))
        self.conn.commit()

    def delete_email_account(self, account_id: int) -> None:
        self.conn.execute("DELETE FROM email_accounts WHERE id = ?", (account_id,))
        self.conn.commit()

    def touch_email_account(self, account_id: int) -> None:
        now = datetime.now(timezone.utc).isoformat()
        self.conn.execute("UPDATE email_accounts SET last_used_at = ? WHERE id = ?", (now, account_id))
        self.conn.commit()

    def get_all_verified_accounts(self) -> list[sqlite3.Row]:
        return list(self.conn.execute(
            "SELECT * FROM email_accounts WHERE is_verified = 1 ORDER BY is_default DESC, id DESC"))
