import asyncio
import json
import sqlite3
from datetime import datetime

from mcp_linkedin_client import LinkedInMCPClient
from contacts import classify_contact, find_company_contacts, rank_contacts
from tailoring import load_master_resume
from unified_contacts import already_contacted, record_contact
from state import DB_PATH, ROOT, load_config, log_run, preflight, trigger_backoff, clear_backoff, prevent_sleep

import llm_client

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
# PM openings/referral, rather than a softer informational opener. The
# "why you specifically" has to come from somewhere real, not be invented —
# company_about (the company's own LinkedIn About text) grounds that.
DIRECT_OUTREACH_PROMPT = """Draft a LinkedIn DM from the candidate to this contact at {company}, a company
the candidate specifically wants to work at — there is no job posting to anchor this message against.
Tone: {tone}

The core of this message must be a SPECIFIC, CREDIBLE reason this candidate would help {company} —
not a generic "I'd love to work here." Ground this in company_about below: pick one real thing it
says about the company's business, scale, or focus, and connect it to ONE concrete piece of the
candidate's own experience that's genuinely relevant (a system they built, a metric they moved).
If company_about doesn't give you enough to make a real connection, say something narrower and
true rather than inventing a "challenge" the company may not actually have — a vague but honest
link beats a specific but fabricated one.

Hard requirements:
- No more than {max_words} words. Be direct, no filler or generic flattery.
- Lead with the specific company-grounded connection above, not a generic self-introduction.
- Directly ask whether {company} has open Product Manager roles, or if they could refer/point to the
  right person — this is the point of the message, not a soft opener.
- Do not invent experience or metrics not present in the candidate's resume. Do not invent facts
  about the company beyond what company_about actually says.
- Include the candidate's portfolio link ({portfolio_url}) once, naturally — e.g. in the sign-off.

Company: {company}
Company's own About text (LinkedIn, use this to ground the message — do not go beyond it):
{company_about}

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


def mark_attempted(conn, company, status, about_excerpt=""):
    conn.execute(
        """INSERT INTO company_outreach_log (company, attempted_at, contact_search_status, about_excerpt)
           VALUES (?, ?, ?, ?)
           ON CONFLICT(company) DO UPDATE SET attempted_at = excluded.attempted_at,
               contact_search_status = excluded.contact_search_status,
               about_excerpt = excluded.about_excerpt""",
        (company, datetime.now().isoformat(), status, about_excerpt),
    )
    conn.commit()


def insert_company_contact(conn, company, contact, rank):
    conn.execute(
        """INSERT INTO company_contacts (company, name, title, profile_url, rank, send_status)
           VALUES (?, ?, ?, ?, ?, 'draft')""",
        (company, contact.get("name"), contact.get("title"), contact.get("profile_url"), rank),
    )
    conn.commit()


def draft_message(company, contact, master_resume, company_about=""):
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
        company_about=company_about or "(not available — keep the connection narrower/more general)",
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
                people, status, reason, about_excerpt = await find_company_contacts(client, synthetic_job, remaining_budget)
                ranked = rank_contacts(people, priority_order, max_contacts)
                if status == "found" and not ranked:
                    status, reason = "no_contacts_found", "contacts were found but none matched a priority title category"

                for i, person in enumerate(ranked, start=1):
                    if client.calls_made >= remaining_budget:
                        break
                    insert_company_contact(conn, company, person, i)

                mark_attempted(conn, company, status, about_excerpt)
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
        if already_contacted(c.get("profile_url")):
            conn.execute(
                "UPDATE company_contacts SET message_draft = ? WHERE id = ?",
                ("(skipped — already contacted via another channel, see unified_contacts)", c["id"]),
            )
            conn.commit()
            continue
        about_row = conn.execute(
            "SELECT about_excerpt FROM company_outreach_log WHERE company = ?", (c["company"],)
        ).fetchone()
        company_about = about_row[0] if about_row else ""
        message = draft_message(c["company"], {"name": c["name"], "title": c["title"]}, master_resume, company_about)
        conn.execute("UPDATE company_contacts SET message_draft = ? WHERE id = ?", (message, c["id"]))
        conn.commit()
        record_contact(c.get("profile_url"), c["name"], c["company"], "company_outreach", "company_contacts", c["id"])
        n_drafted += 1

    conn.close()
    # No email sent here — the consolidated_digest stage builds one combined
    # email across all 3 ways. company_contacts with a draft and
    # send_status='draft' is itself the "pending" signal; that stage queries
    # it directly rather than this function handing off in-memory content.
    return results, n_drafted, errors


if __name__ == "__main__":
    with prevent_sleep():
        results, n_drafted, err = asyncio.run(run_company_outreach())
    if err:
        print(f"Company outreach ended with error (backoff triggered): {err}")
    else:
        print(f"Company outreach complete for {len(results)} companies, {n_drafted} message(s) drafted"
              " — queued for the next consolidated digest.")
