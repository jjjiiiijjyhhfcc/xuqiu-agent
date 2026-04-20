from __future__ import annotations

import sqlite3

from agent_app.storage import Storage


def test_v2_migration_is_idempotent(tmp_path):
    db = tmp_path / "legacy.db"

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
        INSERT INTO usage(month_key, leads_generated, token_input, token_output) VALUES ('2026-04', 3, 10, 20);
        """
    )
    conn.commit()
    conn.close()

    st = Storage(str(db))
    st.init_db()
    default_account_id = st.ensure_default_account("default")

    assert default_account_id > 0
    usage = st.get_usage(default_account_id, "2026-04")
    assert usage is not None
    assert int(usage["leads_generated"]) == 3

    st.init_db()
    st.ensure_default_account("default")
    usage2 = st.get_usage(default_account_id, "2026-04")
    assert usage2 is not None
    assert int(usage2["leads_generated"]) == 3
