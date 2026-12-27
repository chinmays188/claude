"""Single source of truth for 'have we already contacted this person' —
Way 1 (company_outreach) and Way 2 (job-based contacts.py/outreach.py) are
independent pipelines that could otherwise message the same LinkedIn
profile twice without either knowing about the other. identity_key is the
LinkedIn profile_url for outbound outreach, or the recruiter's email for
inbound Naukri Nvites (a different direction — tracked for history, not
dedup, since there's no risk of us double-messaging someone reaching out
to us)."""
import sqlite3
from datetime import datetime

from state import DB_PATH


def already_contacted(identity_key):
    if not identity_key:
        return False
    conn = sqlite3.connect(DB_PATH)
    row = conn.execute(
        "SELECT 1 FROM unified_contacts WHERE identity_key = ?", (identity_key,)
    ).fetchone()
    conn.close()
    return row is not None


def record_contact(identity_key, name, company, source, source_table=None, source_id=None, status="draft"):
    """Upsert — first contact sets first_contacted_at, every call refreshes
    last_contacted_at. Returns True if this identity_key already existed
    (i.e. this is a repeat contact through some channel)."""
    if not identity_key:
        return False
    now = datetime.now().isoformat()
    conn = sqlite3.connect(DB_PATH)
    existed = conn.execute(
        "SELECT 1 FROM unified_contacts WHERE identity_key = ?", (identity_key,)
    ).fetchone() is not None
    conn.execute(
        """INSERT INTO unified_contacts
               (identity_key, name, company, source, source_table, source_id, status, first_contacted_at, last_contacted_at)
           VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)
           ON CONFLICT(identity_key) DO UPDATE SET
               last_contacted_at = excluded.last_contacted_at""",
        (identity_key, name, company, source, source_table, source_id, status, now, now),
    )
    conn.commit()
    conn.close()
    return existed
