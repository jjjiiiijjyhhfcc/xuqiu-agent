from __future__ import annotations

import sqlite3

from agent_app.storage import Storage


def test_v3_stripe_webhook_migration_is_idempotent(tmp_path):
    db = tmp_path / "legacy_v3.db"

    conn = sqlite3.connect(str(db))
    cur = conn.cursor()
    cur.executescript(
        """
        CREATE TABLE campaigns (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            name TEXT NOT NULL,
            offer TEXT NOT NULL,
            tone TEXT NOT NULL,
            goal TEXT NOT NULL,
            created_at TEXT NOT NULL
        );

        CREATE TABLE drafts (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            campaign_id INTEGER NOT NULL,
            lead_id INTEGER NOT NULL,
            company TEXT NOT NULL,
            subject TEXT NOT NULL,
            first_touch TEXT NOT NULL,
            follow_up_1 TEXT NOT NULL,
            follow_up_2 TEXT NOT NULL,
            strategy_angle TEXT NOT NULL,
            status TEXT NOT NULL,
            risk_flags TEXT
        );

        CREATE TABLE usage (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            month_key TEXT NOT NULL,
            leads_generated INTEGER NOT NULL DEFAULT 0,
            token_input INTEGER NOT NULL DEFAULT 0,
            token_output INTEGER NOT NULL DEFAULT 0
        );
        """
    )
    conn.commit()
    conn.close()

    st = Storage(str(db))
    st.init_db()
    st.ensure_default_account("default")

    cur = st.conn.cursor()
    table = cur.execute("SELECT name FROM sqlite_master WHERE type='table' AND name='stripe_webhook_events'").fetchone()
    assert table is not None

    migration = cur.execute("SELECT 1 FROM schema_migrations WHERE version = 'v3_stripe_webhooks'").fetchone()
    assert migration is not None

    st.init_db()
    st.ensure_default_account("default")

    migration2 = cur.execute("SELECT COUNT(*) AS c FROM schema_migrations WHERE version = 'v3_stripe_webhooks'").fetchone()
    assert migration2 is not None
    assert int(migration2[0]) == 1
