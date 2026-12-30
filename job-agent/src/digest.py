import html as _html_mod
import os
import smtplib
import sqlite3
from email.message import EmailMessage
from pathlib import Path

from state import DB_PATH, load_config, ROOT

# Human-readable fallback per contact_search_status, shown in the digest when
# no contacts were found — status alone ("no_contacts_found") doesn't tell
# the reader whether it's worth manually searching or a dead end.
_CONTACT_STATUS_EXPLANATIONS = {
    "not_attempted": "Contact search was not yet run for this job.",
    "company_unverified": "Could not confirm this company's LinkedIn page, so contact search was skipped.",
    "no_contacts_found": "Company was verified but no matching employees were found via LinkedIn.",
}

# Shared HTML building blocks so every outbound email (consolidated digest,
# diff/pointers review) looks like one visual system instead of each module
# inventing its own card/section markup.
CARD_STYLE = ("background:#ffffff;border:1px solid #e3e3ea;border-radius:10px;"
              "padding:16px 18px;margin:12px 0;box-shadow:0 1px 2px rgba(0,0,0,0.04);")
STEP_LABEL_STYLE = ("display:inline-block;font-size:11px;font-weight:700;letter-spacing:.03em;"
                    "text-transform:uppercase;color:#fff;border-radius:4px;padding:2px 8px;margin-bottom:6px;")
SECTION_COLORS = {"way1": "#2e7d32", "way2": "#1565c0", "way3": "#e65100", "msgs": "#6a1b9a", "review": "#9b1c1c", "whatsapp": "#128c5e"}


def esc(text):
    """HTML-escape, preserving line breaks as <br>."""
    return _html_mod.escape(str(text or "")).replace("\n", "<br>")


def html_section(title, color, count, inner_html):
    return (
        f'<div style="margin:28px 0;">'
        f'<div style="display:flex;align-items:center;gap:10px;border-bottom:2px solid {color};padding-bottom:8px;margin-bottom:4px;">'
        f'<h2 style="margin:0;font-size:16px;color:{color};">{esc(title)}</h2>'
        f'<span style="background:{color};color:#fff;font-size:11px;font-weight:700;border-radius:999px;padding:2px 9px;">{count}</span>'
        f'</div>'
        f'{inner_html}</div>'
    )


def step_label(text, color):
    return f'<span style="{STEP_LABEL_STYLE}background:{color};">{esc(text)}</span>'


def stat_pill(n, label):
    return (f'<div style="text-align:center;flex:1;min-width:70px;">'
            f'<div style="font-size:20px;font-weight:700;">{n}</div>'
            f'<div style="font-size:11px;color:#666;text-transform:uppercase;letter-spacing:.03em;">{esc(label)}</div>'
            f'</div>')


def stat_bar(pills_html, footer_note="Nothing below is sent until you approve it."):
    return (
        '<div style="background:#f3f5fa;border-radius:10px;padding:16px 18px;margin-bottom:22px;">'
        f'<div style="display:flex;flex-wrap:wrap;gap:8px;">{pills_html}</div>'
        f'<div style="font-size:12px;color:#666;text-align:center;margin-top:10px;border-top:1px solid #e0e3eb;padding-top:8px;">'
        f'{esc(footer_note)}</div>'
        '</div>'
    )


def email_shell(title, body_html):
    return (
        '<div style="font-family:-apple-system,Helvetica,Arial,sans-serif;max-width:680px;'
        'margin:0 auto;color:#1a1a1a;background:#ffffff;">'
        '<div style="background:#1a1a2e;color:#fff;padding:20px 22px;border-radius:10px 10px 0 0;">'
        f'<h1 style="margin:0;font-size:18px;">{esc(title)}</h1></div>'
        f'<div style="padding:20px 16px;">{body_html}</div>'
        '</div>'
    )


def build_digest_for_job(conn, job):
    contacts = conn.execute(
        "SELECT * FROM contacts WHERE job_id = ? ORDER BY rank", (job["id"],)
    ).fetchall()

    lines = [
        f"Job: {job['title']} at {job['company']} ({job['location']})",
        f"Job posting: {job['job_url']}",
        f"Relevance score: {job['relevance_score']:.2f}",
        f"Why this score: {job['relevance_reason'] or 'n/a'}",
        f"Posted: {job.get('posted_at', 'n/a')}",
        "",
    ]
    if contacts:
        lines.append("Ranked contacts and drafted outreach (nothing is sent until you approve each one):")
        lines.append("")
        for c in contacts:
            lines.append(f"{c['rank']}. {c['name']} — {c['title']}")
            lines.append(f"   Profile: {c['profile_url']}")
            lines.append(f"   Step 1 — connection request note (send this first, most are not 1st-degree): {c['connection_note'] or 'n/a'}")
            lines.append(f"   Step 2 — message draft (send after they accept): {c['message_draft']}")
            lines.append("")
    else:
        explanation = _CONTACT_STATUS_EXPLANATIONS.get(
            job["contact_search_status"], job["contact_search_status"],
        )
        lines.append(f"No contacts found. Reason: {explanation}")
        lines.append("")

    # Naukri job ids are full URLs (contain "/"), and the rendered PDF's
    # filename has those replaced with "_" (see tailoring.py's
    # approve_and_render/apply_resume_addition) — glob here must sanitize
    # the id the same way, or a Naukri job's PDF silently never matches and
    # gets dropped from the digest with no error (caught via a real missing
    # attachment, not by inspection).
    safe_job_id = job["id"].replace("/", "_")
    tailored_resume = list((ROOT / "resume" / "tailored").glob(f"{safe_job_id}_*.pdf"))
    resume_path = str(tailored_resume[0]) if tailored_resume else None

    return "\n".join(lines), resume_path


def build_all_digests():
    conn = sqlite3.connect(DB_PATH)
    conn.row_factory = sqlite3.Row
    jobs = conn.execute("SELECT * FROM jobs WHERE status = 'tailored'").fetchall()

    digests = []
    for row in jobs:
        job = dict(row)
        body, resume_path = build_digest_for_job(conn, job)
        digests.append({"job": job, "body": body, "resume_path": resume_path})

    conn.close()
    return digests


def send_digest_email(subject, body, resume_paths, gmail_address, gmail_app_password, to_address, html_body=None):
    """SMTP send — only call this once Gmail app-password is configured
    (config/.env). resume_paths: None, a single path (back-compat), or a
    list of paths — one consolidated digest can carry multiple tailored
    resumes (one per job), unlike the old per-job send. html_body: optional
    — when given, sends multipart/alternative (plain text fallback + HTML),
    so the email renders with real formatting in clients that support it."""
    msg = EmailMessage()
    msg["Subject"] = subject
    msg["From"] = gmail_address
    msg["To"] = to_address
    msg.set_content(body)
    if html_body:
        msg.add_alternative(html_body, subtype="html")

    if isinstance(resume_paths, (str, Path)):
        resume_paths = [resume_paths]
    for resume_path in (resume_paths or []):
        if resume_path and Path(resume_path).exists():
            with open(resume_path, "rb") as f:
                data = f.read()
            msg.add_attachment(
                data,
                maintype="application",
                subtype="pdf",
                filename=Path(resume_path).name,
            )

    with smtplib.SMTP_SSL("smtp.gmail.com", 465) as smtp:
        smtp.login(gmail_address, gmail_app_password)
        smtp.send_message(msg)


def mark_digested(job_id):
    conn = sqlite3.connect(DB_PATH)
    conn.execute("UPDATE jobs SET status = 'digested' WHERE id = ?", (job_id,))
    conn.commit()
    conn.close()


def send_consolidated_digest():
    """One email across all 3 ways, instead of a separate send per source —
    per explicit user decision. Builds fresh from the DB each time, so a
    call that ran on an earlier, interrupted invocation still gets picked
    up here rather than silently lost. Lives here (not orchestrator.py) so
    tailoring.py can call it directly right after an approval, without an
    orchestrator -> tailoring -> orchestrator import cycle."""
    gmail_address = os.environ.get("GMAIL_ADDRESS")
    gmail_app_password = os.environ.get("GMAIL_APP_PASSWORD")
    if not (gmail_address and gmail_app_password):
        return "GMAIL not configured — digest built but not sent"

    sections = []       # plain-text fallback
    html_sections = []  # real HTML
    resume_paths = []

    job_digests = build_all_digests()
    if job_digests:
        sections.append(f"=== WAY 2: JOB DIGEST ({len(job_digests)} job(s)) ===\n")
        job_cards = []
        for d in job_digests:
            job = d["job"]
            sections.append(f"--- {job['title']} @ {job['company']} ---\n{d['body']}")
            if d["resume_path"]:
                resume_paths.append(d["resume_path"])
            # d["body"]'s first paragraph (title/posting/score/reason) duplicates
            # what the card header already shows — only render what follows it
            # (contacts and outreach drafts) to avoid repeating the same text twice.
            _, _, contacts_part = d["body"].partition("\n\n")
            job_cards.append(
                f'<div style="{CARD_STYLE}">'
                f'<div style="display:flex;justify-content:space-between;align-items:baseline;flex-wrap:wrap;gap:6px;">'
                f'<div><strong style="font-size:15px;">{esc(job["title"])}</strong>'
                f'<div style="color:#555;font-size:13px;">{esc(job["company"])} &middot; {esc(job["location"])}</div></div>'
                f'<span style="background:#eef4fc;color:{SECTION_COLORS["way2"]};font-size:12px;font-weight:700;'
                f'border-radius:999px;padding:2px 10px;white-space:nowrap;">Relevance {job["relevance_score"]:.2f}</span>'
                f'</div>'
                f'<div style="margin-top:6px;"><a href="{esc(job["job_url"])}" style="font-size:13px;">View job posting &rarr;</a></div>'
                f'<div style="color:#555;font-size:13px;margin-top:6px;font-style:italic;">{esc(job["relevance_reason"] or "")}</div>'
                f'<div style="margin-top:10px;padding-top:10px;border-top:1px solid #eee;white-space:pre-wrap;font-size:13px;">{esc(contacts_part)}</div>'
                f'</div>'
            )
        html_sections.append(html_section(
            "Way 2 — Job Digest", SECTION_COLORS["way2"], len(job_digests), "".join(job_cards)))

    conn = sqlite3.connect(DB_PATH)
    conn.row_factory = sqlite3.Row
    company_rows = conn.execute(
        """SELECT * FROM company_contacts WHERE message_draft IS NOT NULL
           AND send_status = 'draft' ORDER BY company, rank"""
    ).fetchall()
    if company_rows:
        lines = [f"=== WAY 1: PROACTIVE COMPANY OUTREACH ({len(company_rows)} draft(s)) ===\n"]
        contact_cards = []
        for row in company_rows:
            c = dict(row)
            lines += [
                "-" * 70,
                f"Company: {c['company']}  |  Contact: {c['name']} ({c['title']})",
                f"Profile: {c['profile_url']}", "",
                f"Step 1 — connection request note (send this first, most are not 1st-degree): {c.get('connection_note') or 'n/a'}",
                "",
                f"Step 2 — message draft (send after they accept): {c['message_draft']}", "",
            ]
            contact_cards.append(
                f'<div style="{CARD_STYLE}">'
                f'<strong style="font-size:15px;">{esc(c["company"])}</strong>'
                f'<div style="color:#555;font-size:13px;">{esc(c["name"])} &middot; {esc(c["title"])}</div>'
                f'<div style="margin-top:2px;"><a href="{esc(c["profile_url"])}" style="font-size:13px;">View profile &rarr;</a></div>'
                f'<div style="margin-top:10px;padding-top:10px;border-top:1px solid #eee;">'
                f'{step_label("Step 1 · send first", SECTION_COLORS["way1"])}'
                f'<div style="font-size:13px;white-space:pre-wrap;">{esc(c.get("connection_note") or "n/a")}</div></div>'
                f'<div style="margin-top:10px;">'
                f'{step_label("Step 2 · after they accept", "#777")}'
                f'<div style="font-size:13px;white-space:pre-wrap;">{esc(c["message_draft"])}</div></div>'
                f'</div>'
            )
        sections.append("\n".join(lines))
        html_sections.append(html_section(
            "Way 1 — Proactive Company Outreach", SECTION_COLORS["way1"], len(company_rows), "".join(contact_cards)))

    nvite_rows = conn.execute(
        "SELECT id, content FROM pending_digest_items WHERE section = 'naukri_nvites' AND sent = 0"
    ).fetchall()
    if nvite_rows:
        sections.append("=== WAY 3: NAUKRI NVITES ===\n" + "\n\n".join(r["content"] for r in nvite_rows))
        html_sections.append(html_section(
            "Way 3 — Naukri NVites", SECTION_COLORS["way3"], len(nvite_rows),
            "".join(f'<div style="{CARD_STYLE}font-size:13px;white-space:pre-wrap;">{esc(r["content"])}</div>' for r in nvite_rows)))

    message_rows = conn.execute(
        "SELECT id, content FROM pending_digest_items WHERE section = 'linkedin_messages' AND sent = 0"
    ).fetchall()
    if message_rows:
        sections.append("=== LINKEDIN MESSAGES ===\n" + "\n\n".join(r["content"] for r in message_rows))
        html_sections.append(html_section(
            "LinkedIn Messages", SECTION_COLORS["msgs"], len(message_rows),
            "".join(f'<div style="{CARD_STYLE}font-size:13px;white-space:pre-wrap;">{esc(r["content"])}</div>' for r in message_rows)))

    whatsapp_rows = conn.execute(
        "SELECT id, content FROM pending_digest_items WHERE section = 'whatsapp_leads' AND sent = 0"
    ).fetchall()
    if whatsapp_rows:
        sections.append("=== WHATSAPP LEADS ===\n" + "\n\n".join(r["content"] for r in whatsapp_rows))
        html_sections.append(html_section(
            "WhatsApp Leads", SECTION_COLORS["whatsapp"], len(whatsapp_rows),
            "".join(f'<div style="{CARD_STYLE}font-size:13px;white-space:pre-wrap;">{esc(r["content"])}</div>' for r in whatsapp_rows)))

    if not sections:
        conn.close()
        return "nothing pending — no digest sent"

    subject = f"[Job Agent Digest] {len(job_digests)} job(s), {len(company_rows)} company contact(s)"
    body = "\n\n\n".join(sections)

    summary_html = stat_bar(
        stat_pill(len(job_digests), "jobs tailored")
        + stat_pill(len(company_rows), "company drafts")
        + stat_pill(len(nvite_rows), "nvite reports")
        + stat_pill(len(message_rows), "linkedin replies")
        + stat_pill(len(whatsapp_rows), "whatsapp leads")
    )
    html_body = email_shell(
        "Job Agent — Daily Digest", summary_html + "".join(html_sections),
    )

    send_digest_email(subject, body, resume_paths, gmail_address, gmail_app_password,
                       load_config()["digest_email_to"], html_body=html_body)

    for d in job_digests:
        mark_digested(d["job"]["id"])
    if company_rows:
        conn.execute(
            "UPDATE company_contacts SET send_status = 'sent' WHERE id IN ({})".format(
                ",".join(str(dict(r)["id"]) for r in company_rows)
            )
        )
        conn.commit()
    digest_item_ids = [r["id"] for r in nvite_rows] + [r["id"] for r in message_rows] + [r["id"] for r in whatsapp_rows]
    if digest_item_ids:
        conn.execute(
            "UPDATE pending_digest_items SET sent = 1 WHERE id IN ({})".format(
                ",".join(str(i) for i in digest_item_ids)
            )
        )
        conn.commit()
    conn.close()

    return (f"sent: {len(job_digests)} job(s), {len(company_rows)} company contact(s), "
            f"{len(message_rows)} linkedin message(s), "
            f"{len(nvite_rows)} nvite report(s), "
            f"{len(whatsapp_rows)} whatsapp lead(s)")


if __name__ == "__main__":
    digests = build_all_digests()
    for d in digests:
        print(f"--- {d['job']['title']} @ {d['job']['company']} ---")
        print(d["body"])
