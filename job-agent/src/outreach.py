import json
import sqlite3

from dotenv import load_dotenv

import llm_client
from contacts import classify_contact
from state import DB_PATH, ROOT
from resume_profile import load_master_resume, flat_role_bullets
from unified_contacts import already_contacted, record_contact

load_dotenv(ROOT / "config" / ".env", override=True)

MAX_WORDS = 300

TONE_BY_CATEGORY = {
    "hiring_manager": "technical and relevant to the role, show genuine understanding of the problem space",
    "recruiter_ta": "transactional, mention the specific req/role by name, concise",
    "same_title_peer": "informational and curious, ask about their experience rather than pitching yourself",
    "function_leadership": "brief and high-level, respectful of their time, no more than 3 sentences",
    "other": "polite, brief, and general",
}

DRAFT_PROMPT = """Draft a LinkedIn DM from the candidate to this contact, for a job outreach purpose.
Tone: {tone}

Hard requirements:
- No more than {max_words} words. Be direct, no filler or generic flattery.
- Identify the specific problem the company/role is trying to solve, based on the job description below.
- Connect that problem to 1-2 concrete pieces of the candidate's past experience (from their resume below)
  that show they can solve it — use real specifics (metrics, systems built), not vague claims.
- Do not invent experience or metrics not present in the candidate's resume.
- Include the candidate's portfolio link ({portfolio_url}) once, naturally — e.g. in the sign-off, not as a separate call-to-action.

Job description:
{jd_text}

Job: {title} at {company}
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
# The longer DRAFT_PROMPT message above is for AFTER they accept the
# connection, not what actually goes out first.
# This contact may have no idea their own company has an opening matching
# this job posting — "I saw you're hiring for X" presumes insider knowledge
# a random employee usually doesn't have. The note should instead read like
# genuine outreach to a peer: a real problem/theme the JD implies the
# company's product team is working on, tied to one real thing the
# candidate has actually done, within a ~200 char hard platform limit.
CONNECTION_NOTE_PROMPT = """Draft a LinkedIn CONNECTION REQUEST note (not a full message) from the
candidate to this contact — this is sent with the invite itself, before they've accepted, so it
must be extremely short.

This contact may not know their company has an opening like this one — do NOT write as if they do
("I saw you're hiring for X", "the role you have open"). Instead, infer from the job description below
what real problem or theme this company's product team is focused on right now, and connect ONE
concrete piece of the candidate's own real experience to it — "I've worked on something in this space"
framing, a genuine reason to connect, not a job-application opener.

Hard requirements:
- STRICT MAXIMUM 200 characters total, including spaces. This is a hard platform limit, not a
  style preference — count characters and cut until you're under it.
- One sentence. Lead with the company's problem/theme and the candidate's matching experience — not
  a generic "I'd love to connect" with no real reason behind it.
- No portfolio link, no multi-part pitch, no job titles/req mentions — there is no room for any of it.
- Do not invent experience or facts not present in the candidate's resume below, and do not invent a
  company problem beyond what the job description actually implies.

Job description (context only — the contact likely hasn't seen this posting):
{jd_text}

Company: {company}
Contact: {contact_name}, {contact_title}
Candidate name: {candidate_name}
Candidate's real experience (use only what's here):
{resume_bullets}

Return ONLY the note text, nothing else.
"""


def draft_connection_note(job, contact, master_resume):
    resume_bullets = [
        b for role in master_resume["experience"] for b in flat_role_bullets(role)
    ]
    prompt = CONNECTION_NOTE_PROMPT.format(
        jd_text=(job.get("jd_text") or "")[:4000],
        company=job["company"],
        contact_name=contact["name"], contact_title=contact["title"],
        candidate_name=master_resume["name"],
        resume_bullets="\n".join(f"- {b}" for b in resume_bullets),
    )
    note = llm_client.complete(prompt).strip()
    return note[:200]  # hard backstop in case the model doesn't comply


def draft_message(job, contact, master_resume):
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
    prompt = DRAFT_PROMPT.format(
        tone=tone,
        max_words=MAX_WORDS,
        jd_text=(job.get("jd_text") or "")[:4000],
        title=job["title"],
        company=job["company"],
        contact_name=contact["name"],
        contact_title=contact["title"],
        candidate_name=master_resume["name"],
        resume_json=json.dumps(resume_summary),
        portfolio_url=master_resume["contact"]["portfolio_url"],
    )
    return llm_client.complete(prompt).strip()


def run_outreach_drafting():
    master_resume = load_master_resume()
    conn = sqlite3.connect(DB_PATH)
    conn.row_factory = sqlite3.Row

    contacts = conn.execute(
        """SELECT contacts.*, jobs.title as job_title, jobs.company as job_company,
                  jobs.jd_text as job_jd_text
           FROM contacts JOIN jobs ON contacts.job_id = jobs.id
           WHERE contacts.message_draft IS NULL"""
    ).fetchall()

    drafted = 0
    for row in contacts:
        c = dict(row)
        if already_contacted(c.get("profile_url")):
            # Already reached out to this exact LinkedIn profile through
            # some other channel (e.g. company_outreach) — skip drafting a
            # second message to the same real person.
            conn.execute(
                "UPDATE contacts SET message_draft = ? WHERE id = ?",
                ("(skipped — already contacted via another channel, see unified_contacts)", c["id"]),
            )
            conn.commit()
            continue
        job = {"title": c["job_title"], "company": c["job_company"], "jd_text": c["job_jd_text"]}
        contact = {"name": c["name"], "title": c["title"]}
        message = draft_message(job, contact, master_resume)
        note = draft_connection_note(job, contact, master_resume)
        conn.execute(
            "UPDATE contacts SET message_draft = ?, connection_note = ? WHERE id = ?",
            (message, note, c["id"]),
        )
        conn.commit()
        record_contact(c.get("profile_url"), c["name"], c["job_company"], "job_outreach", "contacts", c["id"])
        drafted += 1

    conn.close()
    return drafted


if __name__ == "__main__":
    n = run_outreach_drafting()
    print(f"Drafted {n} outreach messages.")
