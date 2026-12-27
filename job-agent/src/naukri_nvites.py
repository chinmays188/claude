import asyncio
import os
from pathlib import Path
from datetime import datetime

from dotenv import load_dotenv

from naukri_mcp_client import NaukriMCPClient
from digest import send_digest_email
from state import ROOT, preflight, load_config, log_run, trigger_backoff, clear_backoff, prevent_sleep

load_dotenv(ROOT / "config" / ".env", override=True)

SOURCE = "naukri"


async def run_nvite_review():
    """Reads every Naukri NVite (recruiter invite), scores fit against the
    candidate/targets block in naukri_mcp_config.json, and emails the
    resulting action list + drafted follow-up emails for review. Read-only
    on Naukri itself (naukri_review_nvites only marks invites as read) —
    nothing is ever applied, declined, or sent without you doing it
    yourself after reading the digest."""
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
        gmail_address = os.environ.get("GMAIL_ADDRESS")
        gmail_app_password = os.environ.get("GMAIL_APP_PASSWORD")
        if gmail_address and gmail_app_password:
            config = load_config()
            subject = f"[Naukri NVites] {datetime.now():%Y-%m-%d} review"
            send_digest_email(subject, report, None, gmail_address, gmail_app_password, config["digest_email_to"])
        else:
            print("GMAIL not configured — NVite report generated but not emailed")

    return report, errors


if __name__ == "__main__":
    with prevent_sleep():
        report, err = asyncio.run(run_nvite_review())
    if err:
        print(f"NVite review ended with error (backoff triggered): {err}")
    else:
        print("NVite review complete — digest emailed." if report else "NVite review complete — nothing to report.")
