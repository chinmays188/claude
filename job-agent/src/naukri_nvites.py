import asyncio
import re
import sqlite3
from datetime import datetime

from dotenv import load_dotenv

from naukri_mcp_client import NaukriMCPClient
from unified_contacts import record_contact
from state import ROOT, DB_PATH, preflight, log_run, trigger_backoff, clear_backoff, prevent_sleep

_EMAIL_RE = re.compile(r"[\w.+-]+@[\w-]+\.[\w.-]+")

load_dotenv(ROOT / "config" / ".env", override=True)

SOURCE = "naukri"


async def run_nvite_review():
    """Reads every Naukri NVite (recruiter invite), scores fit against the
    candidate/targets block in naukri_mcp_config.json, and stashes the
    resulting action list + drafted follow-up emails as a pending digest
    item — the consolidated_digest stage sends one combined email across
    all 3 ways, not a separate one per source. Read-only on Naukri itself
    (naukri_review_nvites only marks invites as read) — nothing is ever
    applied, declined, or sent without you doing it yourself after
    reading the digest."""
    remaining_budget = preflight(SOURCE)
    calls_made = 0
    errors = None
    report = None

    try:
        async with NaukriMCPClient() as client:
            if client.calls_made >= remaining_budget:
                raise RuntimeError("no naukri call budget remaining today")
            report = await client.review_nvites(max_items=80, only_unread=True)
            calls_made = client.calls_made
        clear_backoff(SOURCE)
    except Exception as e:
        errors = str(e)
        trigger_backoff(SOURCE)
    finally:
        log_run(calls_made=calls_made, errors=errors, source=SOURCE)

    if report:
        # Logged for cross-channel history only — this direction is
        # inbound (recruiters reaching out to Chinmay), so there's no
        # double-outreach risk to dedup against, unlike job_outreach/
        # company_outreach. Report is free text, not structured data at
        # this layer, so a plain email regex is "good enough" here.
        for email in set(_EMAIL_RE.findall(report)):
            record_contact(email, None, None, "naukri_nvite")

        conn = sqlite3.connect(DB_PATH)
        conn.execute(
            "INSERT INTO pending_digest_items (section, content, created_at) VALUES (?, ?, ?)",
            ("naukri_nvites", report, datetime.now().isoformat()),
        )
        conn.commit()
        conn.close()

    return report, errors


if __name__ == "__main__":
    with prevent_sleep():
        report, err = asyncio.run(run_nvite_review())
    if err:
        print(f"NVite review ended with error (backoff triggered): {err}")
    else:
        print("NVite review complete — queued for the next consolidated digest." if report else "NVite review complete — nothing to report.")
