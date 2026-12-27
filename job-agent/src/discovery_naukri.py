import asyncio
import sqlite3
from datetime import datetime

from naukri_mcp_client import NaukriMCPClient
from naukri_dedup import naukri_job_key
from discovery import load_target_profile, job_exists, insert_job, title_matches_target
from state import DB_PATH, log_run, preflight, trigger_backoff, clear_backoff, prevent_sleep

SOURCE = "naukri"
POSTED_WITHIN_DAYS = 1


async def run_discovery_naukri(max_results=None):
    """Mirrors discovery.run_discovery(), but against Naukri via its own
    MCP server/venv, with its own daily ceiling/backoff (source="naukri"
    throughout) so it can never eat into LinkedIn's budget or vice versa.

    Naukri search results carry no usable jobId (observed null on every
    result during the trial on 2026-12-27), so naukri_job_key() — the
    query-string-stripped URL path — is used as the dedup id instead;
    verified stable across repeated/varied searches for the same posting."""
    remaining_budget = preflight(SOURCE)
    profile = load_target_profile()
    conn = sqlite3.connect(DB_PATH)
    calls_made = 0
    new_jobs = []
    errors = None

    try:
        async with NaukriMCPClient() as client:
            for role in profile["roles"]:
                for location in profile["locations"]:
                    if max_results is not None and len(new_jobs) >= max_results:
                        break
                    if client.calls_made >= remaining_budget:
                        break
                    result = await client.search_jobs(
                        keywords=role.split(), location=location,
                        posted_within_days=POSTED_WITHIN_DAYS, limit=20,
                    )
                    if not isinstance(result, list):
                        continue

                    for card in result:
                        if max_results is not None and len(new_jobs) >= max_results:
                            break
                        if not title_matches_target(card.get("title")):
                            continue
                        url = card.get("url")
                        if not url:
                            continue
                        job_id = naukri_job_key(url)
                        if job_exists(conn, job_id):
                            continue
                        if client.calls_made >= remaining_budget:
                            new_jobs.append({
                                "id": job_id, "title": card.get("title"),
                                "company": card.get("company"), "pending_details": True,
                            })
                            continue

                        details_text = await client.get_job_details(job_url=url)
                        jd_text = details_text if isinstance(details_text, str) else card.get("description", "")

                        insert_job(conn, {
                            "id": job_id,
                            "title": card.get("title"),
                            "company": card.get("company"),
                            "location": card.get("location"),
                            "jd_text": jd_text,
                            "job_url": url,
                        }, source=SOURCE)
                        new_jobs.append({"id": job_id, "title": card.get("title")})
            calls_made = client.calls_made
        clear_backoff(SOURCE)
    except Exception as e:
        errors = str(e)
        trigger_backoff(SOURCE)
    finally:
        log_run(calls_made=calls_made, errors=errors, source=SOURCE)
        conn.close()

    return new_jobs, errors


if __name__ == "__main__":
    with prevent_sleep():
        jobs, err = asyncio.run(run_discovery_naukri())
    if err:
        print(f"Naukri discovery run ended with error (backoff triggered): {err}")
    else:
        print(f"Naukri discovery complete. {len(jobs)} new jobs found.")
