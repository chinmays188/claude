import sqlite3
from pathlib import Path

DB_PATH = Path(__file__).resolve().parent.parent / "data" / "job_agent.db"

SCHEMA = """
CREATE TABLE IF NOT EXISTS jobs (
    id TEXT PRIMARY KEY,
    title TEXT NOT NULL,
    company TEXT NOT NULL,
    location TEXT,
    jd_text TEXT,
    posted_at TEXT,
    first_seen_at TEXT NOT NULL,
    relevance_score REAL,
    relevance_reason TEXT,
    job_url TEXT,
    contact_search_status TEXT NOT NULL DEFAULT 'not_attempted'
        CHECK (contact_search_status IN
            ('not_attempted', 'found', 'no_contacts_found', 'company_unverified')),
    tailoring_diff TEXT,
    status TEXT NOT NULL DEFAULT 'new'
        CHECK (status IN ('new', 'scored', 'tailor_pending_review', 'tailored', 'digested', 'rejected', 'scoring_failed')),
    source TEXT NOT NULL DEFAULT 'linkedin'
        CHECK (source IN ('linkedin', 'linkedin_post', 'naukri'))
);

CREATE TABLE IF NOT EXISTS contacts (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    job_id TEXT NOT NULL REFERENCES jobs(id),
    name TEXT NOT NULL,
    title TEXT,
    profile_url TEXT,
    rank INTEGER,
    message_draft TEXT,
    connection_note TEXT,
    send_status TEXT NOT NULL DEFAULT 'draft'
        CHECK (send_status IN ('draft', 'approved', 'sent'))
);

CREATE TABLE IF NOT EXISTS company_outreach_log (
    company TEXT PRIMARY KEY,
    attempted_at TEXT NOT NULL,
    contact_search_status TEXT NOT NULL DEFAULT 'not_attempted'
        CHECK (contact_search_status IN
            ('not_attempted', 'found', 'no_contacts_found', 'company_unverified')),
    about_excerpt TEXT
);

CREATE TABLE IF NOT EXISTS company_contacts (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    company TEXT NOT NULL,
    name TEXT NOT NULL,
    title TEXT,
    profile_url TEXT,
    rank INTEGER,
    message_draft TEXT,
    connection_note TEXT,
    send_status TEXT NOT NULL DEFAULT 'draft'
        CHECK (send_status IN ('draft', 'approved', 'sent'))
);

CREATE TABLE IF NOT EXISTS unified_contacts (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    identity_key TEXT NOT NULL UNIQUE,
    name TEXT,
    company TEXT,
    source TEXT NOT NULL
        CHECK (source IN ('job_outreach', 'company_outreach', 'naukri_nvite')),
    source_table TEXT,
    source_id INTEGER,
    status TEXT NOT NULL DEFAULT 'draft'
        CHECK (status IN ('draft', 'approved', 'sent', 'replied', 'interview', 'rejected', 'hired')),
    first_contacted_at TEXT NOT NULL,
    last_contacted_at TEXT NOT NULL,
    notes TEXT
);

CREATE TABLE IF NOT EXISTS pending_digest_items (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    section TEXT NOT NULL,
    content TEXT NOT NULL,
    created_at TEXT NOT NULL,
    sent INTEGER NOT NULL DEFAULT 0
);

CREATE TABLE IF NOT EXISTS run_log (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    timestamp TEXT NOT NULL,
    calls_made INTEGER NOT NULL DEFAULT 0,
    errors TEXT,
    backoff_state TEXT,
    source TEXT NOT NULL DEFAULT 'linkedin'
);

CREATE TABLE IF NOT EXISTS stage_runs (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    run_id TEXT NOT NULL,
    stage TEXT NOT NULL
        CHECK (stage IN ('discovery', 'scoring', 'tailoring', 'contacts', 'outreach_digest', 'company_outreach', 'naukri_profile_touch', 'naukri_nvites', 'linkedin_messages', 'whatsapp_leads', 'consolidated_digest')),
    status TEXT NOT NULL DEFAULT 'pending'
        CHECK (status IN ('pending', 'running', 'completed', 'failed', 'skipped')),
    started_at TEXT,
    finished_at TEXT,
    result_summary TEXT,
    error TEXT
);

CREATE INDEX IF NOT EXISTS idx_jobs_status ON jobs(status);
CREATE INDEX IF NOT EXISTS idx_contacts_job_id ON contacts(job_id);
CREATE INDEX IF NOT EXISTS idx_stage_runs_run_id ON stage_runs(run_id);
CREATE INDEX IF NOT EXISTS idx_company_contacts_company ON company_contacts(company);
CREATE INDEX IF NOT EXISTS idx_unified_contacts_identity ON unified_contacts(identity_key);
"""


def migrate_jobs_table(conn):
    """SQLite can't ALTER a CHECK constraint or add it retroactively, so bring
    an existing jobs table up to the current schema via rebuild-and-copy."""
    cols = [row[1] for row in conn.execute("PRAGMA table_info(jobs)").fetchall()]

    if "relevance_reason" not in cols:
        conn.executescript("""
            ALTER TABLE jobs RENAME TO jobs_old;

            CREATE TABLE jobs (
                id TEXT PRIMARY KEY,
                title TEXT NOT NULL,
                company TEXT NOT NULL,
                location TEXT,
                jd_text TEXT,
                posted_at TEXT,
                first_seen_at TEXT NOT NULL,
                relevance_score REAL,
                relevance_reason TEXT,
                status TEXT NOT NULL DEFAULT 'new'
                    CHECK (status IN ('new', 'scored', 'tailored', 'digested', 'rejected', 'scoring_failed'))
            );

            INSERT INTO jobs (id, title, company, location, jd_text, posted_at,
                               first_seen_at, relevance_score, status)
            SELECT id, title, company, location, jd_text, posted_at,
                   first_seen_at, relevance_score, status
            FROM jobs_old;

            DROP TABLE jobs_old;
            CREATE INDEX IF NOT EXISTS idx_jobs_status ON jobs(status);
        """)
        conn.commit()
        print("Migrated jobs table: added relevance_reason, added 'scoring_failed' status")
        cols = [row[1] for row in conn.execute("PRAGMA table_info(jobs)").fetchall()]

    if "job_url" not in cols:
        conn.executescript("""
            ALTER TABLE jobs RENAME TO jobs_old;

            CREATE TABLE jobs (
                id TEXT PRIMARY KEY,
                title TEXT NOT NULL,
                company TEXT NOT NULL,
                location TEXT,
                jd_text TEXT,
                posted_at TEXT,
                first_seen_at TEXT NOT NULL,
                relevance_score REAL,
                relevance_reason TEXT,
                job_url TEXT,
                contact_search_status TEXT NOT NULL DEFAULT 'not_attempted'
                    CHECK (contact_search_status IN
                        ('not_attempted', 'found', 'no_contacts_found', 'company_unverified')),
                status TEXT NOT NULL DEFAULT 'new'
                    CHECK (status IN ('new', 'scored', 'tailored', 'digested', 'rejected', 'scoring_failed'))
            );

            INSERT INTO jobs (id, title, company, location, jd_text, posted_at,
                               first_seen_at, relevance_score, relevance_reason,
                               job_url, status)
            SELECT id, title, company, location, jd_text, posted_at,
                   first_seen_at, relevance_score, relevance_reason,
                   'https://www.linkedin.com/jobs/view/' || id || '/', status
            FROM jobs_old;

            DROP TABLE jobs_old;
            CREATE INDEX IF NOT EXISTS idx_jobs_status ON jobs(status);
        """)
        conn.commit()
        print("Migrated jobs table: added job_url (backfilled), contact_search_status")
        cols = [row[1] for row in conn.execute("PRAGMA table_info(jobs)").fetchall()]

    if "tailoring_diff" not in cols:
        conn.executescript("""
            ALTER TABLE jobs RENAME TO jobs_old;

            CREATE TABLE jobs (
                id TEXT PRIMARY KEY,
                title TEXT NOT NULL,
                company TEXT NOT NULL,
                location TEXT,
                jd_text TEXT,
                posted_at TEXT,
                first_seen_at TEXT NOT NULL,
                relevance_score REAL,
                relevance_reason TEXT,
                job_url TEXT,
                contact_search_status TEXT NOT NULL DEFAULT 'not_attempted'
                    CHECK (contact_search_status IN
                        ('not_attempted', 'found', 'no_contacts_found', 'company_unverified')),
                tailoring_diff TEXT,
                status TEXT NOT NULL DEFAULT 'new'
                    CHECK (status IN ('new', 'scored', 'tailor_pending_review', 'tailored', 'digested', 'rejected', 'scoring_failed'))
            );

            INSERT INTO jobs (id, title, company, location, jd_text, posted_at,
                               first_seen_at, relevance_score, relevance_reason,
                               job_url, contact_search_status, status)
            SELECT id, title, company, location, jd_text, posted_at,
                   first_seen_at, relevance_score, relevance_reason,
                   job_url, contact_search_status, status
            FROM jobs_old;

            DROP TABLE jobs_old;
            CREATE INDEX IF NOT EXISTS idx_jobs_status ON jobs(status);
        """)
        conn.commit()
        print("Migrated jobs table: added tailoring_diff, widened status to include 'tailor_pending_review'")
        cols = [row[1] for row in conn.execute("PRAGMA table_info(jobs)").fetchall()]

    if "source" not in cols:
        conn.executescript("""
            ALTER TABLE jobs RENAME TO jobs_old;

            CREATE TABLE jobs (
                id TEXT PRIMARY KEY,
                title TEXT NOT NULL,
                company TEXT NOT NULL,
                location TEXT,
                jd_text TEXT,
                posted_at TEXT,
                first_seen_at TEXT NOT NULL,
                relevance_score REAL,
                relevance_reason TEXT,
                job_url TEXT,
                contact_search_status TEXT NOT NULL DEFAULT 'not_attempted'
                    CHECK (contact_search_status IN
                        ('not_attempted', 'found', 'no_contacts_found', 'company_unverified')),
                tailoring_diff TEXT,
                status TEXT NOT NULL DEFAULT 'new'
                    CHECK (status IN ('new', 'scored', 'tailor_pending_review', 'tailored', 'digested', 'rejected', 'scoring_failed')),
                source TEXT NOT NULL DEFAULT 'linkedin'
                    CHECK (source IN ('linkedin', 'linkedin_post', 'naukri'))
            );

            INSERT INTO jobs (id, title, company, location, jd_text, posted_at,
                               first_seen_at, relevance_score, relevance_reason,
                               job_url, contact_search_status, tailoring_diff, status, source)
            SELECT id, title, company, location, jd_text, posted_at,
                   first_seen_at, relevance_score, relevance_reason,
                   job_url, contact_search_status, tailoring_diff, status, 'linkedin'
            FROM jobs_old;

            DROP TABLE jobs_old;
            CREATE INDEX IF NOT EXISTS idx_jobs_status ON jobs(status);
        """)
        conn.commit()
        print("Migrated jobs table: added source (backfilled existing rows as 'linkedin')")


def migrate_stage_runs_table(conn):
    """SQLite can't widen a CHECK constraint in place — rebuild-and-copy,
    same pattern as migrate_jobs_table."""
    row = conn.execute(
        "SELECT sql FROM sqlite_master WHERE type='table' AND name='stage_runs'"
    ).fetchone()
    if row and "linkedin_messages" not in (row[0] or ""):
        conn.executescript("""
            ALTER TABLE stage_runs RENAME TO stage_runs_old;

            CREATE TABLE stage_runs (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                run_id TEXT NOT NULL,
                stage TEXT NOT NULL
                    CHECK (stage IN ('discovery', 'scoring', 'tailoring', 'contacts', 'outreach_digest', 'company_outreach', 'naukri_profile_touch', 'naukri_nvites', 'linkedin_messages', 'whatsapp_leads', 'consolidated_digest')),
                status TEXT NOT NULL DEFAULT 'pending'
                    CHECK (status IN ('pending', 'running', 'completed', 'failed', 'skipped')),
                started_at TEXT,
                finished_at TEXT,
                result_summary TEXT,
                error TEXT
            );

            INSERT INTO stage_runs (id, run_id, stage, status, started_at, finished_at, result_summary, error)
            SELECT id, run_id, stage, status, started_at, finished_at, result_summary, error
            FROM stage_runs_old;

            DROP TABLE stage_runs_old;
            CREATE INDEX IF NOT EXISTS idx_stage_runs_run_id ON stage_runs(run_id);
        """)
        conn.commit()
        print("Migrated stage_runs table: widened stage CHECK to include 'linkedin_messages'")


def migrate_stage_runs_table_whatsapp(conn):
    """Same rebuild-and-copy widen as migrate_stage_runs_table, for DBs that
    already picked up 'linkedin_messages' but predate 'whatsapp_leads'."""
    row = conn.execute(
        "SELECT sql FROM sqlite_master WHERE type='table' AND name='stage_runs'"
    ).fetchone()
    if row and "whatsapp_leads" not in (row[0] or ""):
        conn.executescript("""
            ALTER TABLE stage_runs RENAME TO stage_runs_old;

            CREATE TABLE stage_runs (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                run_id TEXT NOT NULL,
                stage TEXT NOT NULL
                    CHECK (stage IN ('discovery', 'scoring', 'tailoring', 'contacts', 'outreach_digest', 'company_outreach', 'naukri_profile_touch', 'naukri_nvites', 'linkedin_messages', 'whatsapp_leads', 'consolidated_digest')),
                status TEXT NOT NULL DEFAULT 'pending'
                    CHECK (status IN ('pending', 'running', 'completed', 'failed', 'skipped')),
                started_at TEXT,
                finished_at TEXT,
                result_summary TEXT,
                error TEXT
            );

            INSERT INTO stage_runs (id, run_id, stage, status, started_at, finished_at, result_summary, error)
            SELECT id, run_id, stage, status, started_at, finished_at, result_summary, error
            FROM stage_runs_old;

            DROP TABLE stage_runs_old;
            CREATE INDEX IF NOT EXISTS idx_stage_runs_run_id ON stage_runs(run_id);
        """)
        conn.commit()
        print("Migrated stage_runs table: widened stage CHECK to include 'whatsapp_leads'")


def migrate_run_log_table(conn):
    cols = [row[1] for row in conn.execute("PRAGMA table_info(run_log)").fetchall()]
    if "source" not in cols:
        conn.execute("ALTER TABLE run_log ADD COLUMN source TEXT NOT NULL DEFAULT 'linkedin'")
        conn.commit()
        print("Migrated run_log table: added source (backfilled existing rows as 'linkedin')")


def migrate_company_outreach_log_table(conn):
    cols = [row[1] for row in conn.execute("PRAGMA table_info(company_outreach_log)").fetchall()]
    if "about_excerpt" not in cols:
        conn.execute("ALTER TABLE company_outreach_log ADD COLUMN about_excerpt TEXT")
        conn.commit()
        print("Migrated company_outreach_log table: added about_excerpt")


def migrate_connection_note_columns(conn):
    for table in ("contacts", "company_contacts"):
        cols = [row[1] for row in conn.execute(f"PRAGMA table_info({table})").fetchall()]
        if "connection_note" not in cols:
            conn.execute(f"ALTER TABLE {table} ADD COLUMN connection_note TEXT")
            conn.commit()
            print(f"Migrated {table} table: added connection_note")


def migrate_jobs_scored_at_column(conn):
    """Lets the diff review email scope its discovery/scoring summary to
    'what scoring just did' rather than first_seen_at (a job can sit
    discovered for a while before scoring actually runs on it)."""
    cols = [row[1] for row in conn.execute("PRAGMA table_info(jobs)").fetchall()]
    if "scored_at" not in cols:
        conn.execute("ALTER TABLE jobs ADD COLUMN scored_at TEXT")
        conn.commit()
        print("Migrated jobs table: added scored_at")


def init_db():
    DB_PATH.parent.mkdir(parents=True, exist_ok=True)
    conn = sqlite3.connect(DB_PATH)
    conn.executescript(SCHEMA)
    conn.commit()
    migrate_jobs_table(conn)
    migrate_stage_runs_table(conn)
    migrate_stage_runs_table_whatsapp(conn)
    migrate_run_log_table(conn)
    migrate_company_outreach_log_table(conn)
    migrate_connection_note_columns(conn)
    migrate_jobs_scored_at_column(conn)
    conn.close()
    print(f"DB initialized at {DB_PATH}")


if __name__ == "__main__":
    init_db()
