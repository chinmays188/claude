import asyncio
import json
import os
import sqlite3
from datetime import datetime

from dotenv import load_dotenv

from mcp_linkedin_client import LinkedInMCPClient
from contacts import classify_contact, find_company_contacts, rank_contacts
from digest import send_digest_email
from tailoring import load_master_resume
from state import DB_PATH, ROOT, load_config, log_run, preflight, trigger_backoff, clear_backoff, prevent_sleep

import llm_client

load_dotenv(ROOT / "config" / ".env", override=True)

TONE_BY_CATEGORY = {
    "hiring_manager": "direct — introduce yourself briefly, ask if they're hiring for Product roles or could point you to the right person",
    "recruiter_ta": "transactional — ask directly whether they have open Product Manager roles right now",
    "same_title_peer": "informational — ask about their experience at the company, then ask if they know of any PM openings",
    "function_leadership": "brief and high-level, no more than 3 sentences, respectful of their time",
    "other": "polite, brief, and general",
}

# No job description to anchor this message against — this is proactive
# outreach to a target company with no specific posting, so the ask is
# direct per the user's explicit choice: introduce yourself, ask about
# PM openings/referral, rather than a softer informational opener.
DIRECT_OUTREACH_PROMPT = """Draft a LinkedIn DM from the candidate to this contact at {company}, a company
the candidate specifically wants to work at — there is no job posting to anchor this message against.
Tone: {tone}

Hard requirements:
- No more than {max_words} words. Be direct, no filler or generic flattery.
- Introduce the candidate briefly (1 sentence) using their real background below.
- Directly ask whether {company} has open Product Manager roles, or if they could refer/point to the
  right person — this is the point of the message, not a soft opener.
- Do not invent experience or metrics not present in the candidate's resume.
- Include the candidate's portfolio link ({portfolio_url}) once, naturally — e.g. in the sign-off.

Company: {company}
Contact: {contact_name}, {contact_title}

Candidate name: {candidate_name}
Candidate resume (JSON — headline, career_summary, and experience bullets):
{resume_json}

Sign off with the candidate's first name and the portfolio link. Return ONLY the message text, no preamble, no subject line.
"""


def load_target_companies():
    path = ROOT / "config" / "target_companies.json"
    if not path.exists():
        return []
    with open(path) as f:
        return json.load(f)


def already_attempted(conn, company):
    row = conn.execute(
        "SELECT 1 FROM company_outreach_log WHERE company = ?", (company,)
    ).fetchone()
    return row is not None


def mark_attempted(conn, company, status):
    conn.execute(
        """INSERT INTO company_outreach_log (company, attempted_at, contact_search_status)
           VALUES (?, ?, ?)
           ON CONFLICT(company) DO UPDATE SET attempted_at = excluded.attempted_at,
               contact_search_status = excluded.contact_search_status""",
        (company, datetime.now().isoformat(), status),
    )
    conn.commit()


def insert_company_contact(conn, company, contact, rank):
    conn.execute(
        """INSERT INTO company_contacts (company, name, title, profile_url, rank, send_status)
           VALUES (?, ?, ?, ?, ?, 'draft')""",
        (company, contact.get("name"), contact.get("title"), contact.get("profile_url"), rank),
    )
    conn.commit()


def draft_message(company, contact, master_resume):
    category = classify_contact(contact["title"])
    tone = TONE_BY_CATEGORY.get(category, TONE_BY_CATEGORY["other"])
    resume_summary = {
        "headline": master_resume["headline"],
        "career_summary": [b["text"] for b in master_resume["career_summary"]],
        "experience": [
            {"title": role["title"], "company": role["company"],
             "bullets": [b["text"] for b in role["bullets"]]}
            for role in master_resume["experience"]
        ],
    }
    prompt = DIRECT_OUTREACH_PROMPT.format(
        tone=tone, max_words=250, company=company,
        contact_name=contact["name"], contact_title=contact["title"],
        candidate_name=master_resume["name"], resume_json=json.dumps(resume_summary),
        portfolio_url=master_resume["contact"]["portfolio_url"],
    )
    return llm_client.complete(prompt).strip()


async def run_company_outreach():
    """For each target company not yet attempted, resolve it on LinkedIn,
    rank contacts (reusing contacts.py's job-outreach logic directly — it
    only needs job["company"], so a synthetic {"company": name} dict works),
    and draft a direct networking message per contact. LinkedIn-only: Naukri
    has no company-directory lookup tool. Same guardrail as everywhere else
    — drafts only, nothing ever sends without explicit per-contact approval."""
    remaining_budget = preflight()
    config = load_config()
    max_contacts = config["max_contacts_per_company"]
    priority_order = config["contact_priority_order"]
    max_companies = config["max_companies_per_cycle"]

    target_companies = load_target_companies()
    master_resume = load_master_resume()

    conn = sqlite3.connect(DB_PATH)
    conn.row_factory = sqlite3.Row

    companies_to_try = [c for c in target_companies if not already_attempted(conn, c)][:max_companies]

    calls_made = 0
    errors = None
    results = []

    try:
        async with LinkedInMCPClient() as client:
            for company in companies_to_try:
                if client.calls_made >= remaining_budget:
                    break
                synthetic_job = {"company": company}
                people, status, reason = await find_company_contacts(client, synthetic_job, remaining_budget)
                ranked = rank_contacts(people, priority_order, max_contacts)
                if status == "found" and not ranked:
                    status, reason = "no_contacts_found", "contacts were found but none matched a priority title category"

                for i, person in enumerate(ranked, start=1):
                    if client.calls_made >= remaining_budget:
                        break
                    insert_company_contact(conn, company, person, i)

                mark_attempted(conn, company, status)
                results.append((company, len(ranked), status, reason))
            calls_made = client.calls_made
        clear_backoff()
    except Exception as e:
        errors = str(e)
        trigger_backoff()
    finally:
        log_run(calls_made=calls_made, errors=errors)

    # Draft messages for any company_contacts without one yet, same as
    # outreach.py's job-based flow — separate step so a partial/failed
    # LinkedIn pass above still gets whatever contacts it did find drafted.
    n_drafted = 0
    rows = conn.execute(
        "SELECT * FROM company_contacts WHERE message_draft IS NULL"
    ).fetchall()
    for row in rows:
        c = dict(row)
        message = draft_message(c["company"], {"name": c["name"], "title": c["title"]}, master_resume)
        conn.execute("UPDATE company_contacts SET message_draft = ? WHERE id = ?", (message, c["id"]))
        conn.commit()
        n_drafted += 1

    digest_sent = False
    if n_drafted:
        rows = conn.execute(
            """SELECT * FROM company_contacts WHERE message_draft IS NOT NULL
               AND send_status = 'draft' ORDER BY company, rank"""
        ).fetchall()
        if rows:
            lines = [f"{len(rows)} proactive company outreach draft(s) awaiting your review — nothing sent.", ""]
            for row in rows:
                c = dict(row)
                lines += [
                    "-" * 70,
                    f"Company: {c['company']}  |  Contact: {c['name']} ({c['title']})",
                    f"Profile: {c['profile_url']}", "",
                    c["message_draft"], "",
                ]
            body = "\n".join(lines)
            gmail_address = os.environ.get("GMAIL_ADDRESS")
            gmail_app_password = os.environ.get("GMAIL_APP_PASSWORD")
            if gmail_address and gmail_app_password:
                config = load_config()
                subject = f"[Company Outreach] {len(rows)} draft(s) — {datetime.now():%Y-%m-%d}"
                send_digest_email(subject, body, None, gmail_address, gmail_app_password, config["digest_email_to"])
                digest_sent = True
            else:
                print("  GMAIL not configured — drafts generated but digest not sent")

    conn.close()
    return results, n_drafted, digest_sent, errors


if __name__ == "__main__":
    with prevent_sleep():
        results, n_drafted, digest_sent, err = asyncio.run(run_company_outreach())
    if err:
        print(f"Company outreach ended with error (backoff triggered): {err}")
    else:
        print(f"Company outreach complete for {len(results)} companies, {n_drafted} message(s) drafted"
              f"{', digest emailed' if digest_sent else ''}.")
