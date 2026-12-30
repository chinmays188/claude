import asyncio
import json
import sqlite3
from datetime import datetime

from mcp_linkedin_client import LinkedInMCPClient
from contacts import classify_contact, find_company_contacts, rank_contacts, finalize_contacts
from resume_profile import load_master_resume, flat_role_bullets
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
Candidate resume (JSON — headline and experience bullets):
{resume_json}

Sign off with the candidate's first name and the portfolio link. Return ONLY the message text, no preamble, no subject line.
"""

# Most of these contacts are not 1st-degree connections — send_message only
# works on profiles already directly messageable, so the real first action
# is connect_with_person, whose invite note LinkedIn caps at roughly 200
# characters (not documented by the tool itself, kept conservative here).
# The longer DIRECT_OUTREACH_PROMPT draft above is for AFTER they accept,
# not what actually goes out first.
CONNECTION_NOTE_PROMPT = """Draft a LinkedIn CONNECTION REQUEST note (not a full message) from the
candidate to this contact at {company} — this is sent with the invite itself, before they've
accepted, so it must be extremely short.

Hard requirements:
- STRICT MAXIMUM 200 characters total, including spaces. This is a hard platform limit, not a
  style preference — count characters and cut until you're under it.
- One sentence. Name one real, specific reason tied to company_about if possible, or just a
  brief honest reason for connecting if there isn't room to fit one.
- No portfolio link, no multi-part pitch — there is no room for either here.
- Do not invent facts about the candidate or the company.

Company: {company}
Company's own About text (for context only — most of this won't fit in 200 characters):
{company_about}

Contact: {contact_name}, {contact_title}
Candidate name: {candidate_name}

Return ONLY the note text, nothing else.
"""


def draft_connection_note(company, contact, master_resume, company_about=""):
    prompt = CONNECTION_NOTE_PROMPT.format(
        company=company, company_about=company_about or "(not available)",
        contact_name=contact["name"], contact_title=contact["title"],
        candidate_name=master_resume["name"],
    )
    note = llm_client.complete(prompt).strip()
    return note[:200]  # hard backstop in case the model doesn't comply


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


def companies_attempted_today(conn):
    """Per the user's explicit "target 2 companies per day, not more" —
    this is a real calendar-day cap, not a per-run cap: if the orchestrator
    runs more than once in a day, the count already spent today still
    limits how many NEW companies get attempted on the next run."""
    today = datetime.now().date().isoformat()
    row = conn.execute(
        "SELECT COUNT(*) FROM company_outreach_log WHERE substr(attempted_at, 1, 10) = ?",
        (today,),
    ).fetchone()
    return row[0]


def get_outreach_tracker(conn=None):
    """Human-readable tracker for 'share with me whenever I ask' — every
    target company attempted so far, in order, plus today's progress
    against the daily cap."""
    own_conn = conn is None
    if own_conn:
        conn = sqlite3.connect(DB_PATH)
        conn.row_factory = sqlite3.Row
    config = load_config()
    daily_cap = config.get("max_companies_per_day", 2)
    today_count = companies_attempted_today(conn)
    rows = conn.execute(
        "SELECT * FROM company_outreach_log ORDER BY attempted_at"
    ).fetchall()
    target_total = len(load_target_companies())
    lines = [
        f"Company outreach tracker: {len(rows)}/{target_total} target companies attempted "
        f"({today_count}/{daily_cap} attempted today).",
        "",
    ]
    for r in rows:
        row = dict(r)
        n_contacts = conn.execute(
            "SELECT COUNT(*) FROM company_contacts WHERE company = ?", (row["company"],)
        ).fetchone()[0]
        n_sent = conn.execute(
            "SELECT COUNT(*) FROM company_contacts WHERE company = ? AND send_status = 'sent'",
            (row["company"],),
        ).fetchone()[0]
        lines.append(
            f"- {row['company']}: {row['attempted_at'][:10]} — {row['contact_search_status']} "
            f"— {n_contacts} contact(s), {n_sent} digested/sent"
        )
    if own_conn:
        conn.close()
    return "\n".join(lines)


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
        "experience": [
            {"title": role["title"], "company": role["company"],
             "bullets": flat_role_bullets(role)}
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
    daily_cap = config.get("max_companies_per_day", 2)

    target_companies = load_target_companies()
    master_resume = load_master_resume()

    conn = sqlite3.connect(DB_PATH)
    conn.row_factory = sqlite3.Row

    # Per the user's explicit "target 2 companies per day, not more" — this
    # is a calendar-day cap (companies_attempted_today), not a per-run cap,
    # so re-running the orchestrator later the same day won't exceed it.
    remaining_today = max(0, daily_cap - companies_attempted_today(conn))
    companies_to_try = [c for c in target_companies if not already_attempted(conn, c)][:remaining_today]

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
                if status == "found" and not rank_contacts(people, priority_order, max_contacts):
                    status, reason = "no_contacts_found", "contacts were found but none matched a priority title category"

                # finalize_contacts also fetches a profile per candidate (to
                # check for SPJIMR education) — new MCP cost for Way 1,
                # which never needed a profile fetch before; accepted per
                # explicit user request to prefer alumni/connections here too.
                finalized = await finalize_contacts(client, people, priority_order, max_contacts, remaining_budget)
                for i, person in enumerate(finalized, start=1):
                    insert_company_contact(conn, company, person, i)

                mark_attempted(conn, company, status, about_excerpt)
                results.append((company, len(finalized), status, reason))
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
        contact = {"name": c["name"], "title": c["title"]}
        message = draft_message(c["company"], contact, master_resume, company_about)
        note = draft_connection_note(c["company"], contact, master_resume, company_about)
        conn.execute(
            "UPDATE company_contacts SET message_draft = ?, connection_note = ? WHERE id = ?",
            (message, note, c["id"]),
        )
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
