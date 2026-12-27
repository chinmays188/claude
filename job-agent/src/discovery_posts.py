import asyncio
import re
import sqlite3

from mcp_linkedin_client import LinkedInMCPClient
from discovery import load_target_profile, job_exists, insert_job, title_matches_target
from state import DB_PATH, preflight, log_run, trigger_backoff, clear_backoff, prevent_sleep

SOURCE = "linkedin_post"
DATE_POSTED_FILTER = "past_week"  # posts are far lower-volume than job listings; a 24h window is too narrow

_JOB_REF_URL_RE = re.compile(r"/jobs/view/(\d+)/?")


def _job_ids_from_refs(result):
    """search_posts's references["search_results"] mixes person/feed_post/job
    entries — only kind=="job" carries a real /jobs/view/<id>/ url, the
    same job_id format search_jobs returns."""
    if not isinstance(result, dict):
        return []
    refs = result.get("references", {}).get("search_results", [])
    ids = []
    for ref in refs:
        if ref.get("kind") != "job":
            continue
        m = _JOB_REF_URL_RE.search(ref.get("url", ""))
        if m:
            ids.append(m.group(1))
    return ids


def parse_job_posting_header(jd_text):
    """get_job_details' job_posting text starts "<Company>\n\n<Title>\n\n
    <Location>, ... · <posted> · ...<more>" — no structured title/company/
    location fields are returned separately, so pull them from these first
    three non-empty lines. Location is truncated at the first " · "."""
    lines = [ln.strip() for ln in (jd_text or "").splitlines() if ln.strip()]
    if len(lines) < 3:
        return None, None, None
    company, title, location_raw = lines[0], lines[1], lines[2]
    location = location_raw.split("·")[0].strip()
    return title, company, location


async def run_discovery_posts(max_results=None):
    """Mirrors discovery.run_discovery(), but sources job_ids from informal
    hiring posts on LinkedIn's Posts tab instead of search_jobs — these
    often appear before a formal job listing exists. Jobs found here flow
    into the exact same jobs table via the exact same job_id format and
    get_job_details() call as discovery.py, just tagged source="linkedin_post"
    so scoring/tailoring/contacts/outreach/digest need no changes at all."""
    remaining_budget = preflight()
    profile = load_target_profile()
    conn = sqlite3.connect(DB_PATH)
    calls_made = 0
    new_jobs = []
    errors = None

    try:
        async with LinkedInMCPClient() as client:
            for role in profile["roles"]:
                if max_results is not None and len(new_jobs) >= max_results:
                    break
                if client.calls_made >= remaining_budget:
                    break
                result = await client.search_posts(
                    keywords=f"{role} hiring", date_posted=DATE_POSTED_FILTER,
                    content_type="job_posts", max_pages=2,
                )
                job_ids = _job_ids_from_refs(result)

                for job_id in job_ids:
                    if max_results is not None and len(new_jobs) >= max_results:
                        break
                    if job_exists(conn, job_id):
                        continue
                    if client.calls_made >= remaining_budget:
                        new_jobs.append({"id": job_id, "pending_details": True})
                        continue

                    details = await client.get_job_details(job_id=job_id)
                    jd_text = (
                        details.get("sections", {}).get("job_posting", "")
                        if isinstance(details, dict) else str(details)
                    )
                    title, company, location = parse_job_posting_header(jd_text)
                    if not title_matches_target(title):
                        continue

                    insert_job(conn, {
                        "id": job_id, "title": title, "company": company,
                        "location": location, "jd_text": jd_text,
                    }, source=SOURCE)
                    new_jobs.append({"id": job_id, "title": title})
            calls_made = client.calls_made
        clear_backoff()
    except Exception as e:
        errors = str(e)
        trigger_backoff()
    finally:
        log_run(calls_made=calls_made, errors=errors)
        conn.close()

    return new_jobs, errors


if __name__ == "__main__":
    with prevent_sleep():
        jobs, err = asyncio.run(run_discovery_posts())
    if err:
        print(f"Post discovery run ended with error (backoff triggered): {err}")
    else:
        print(f"Post discovery complete. {len(jobs)} new jobs found.")
