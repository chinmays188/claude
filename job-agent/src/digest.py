import html as _html_mod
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
SECTION_COLORS = {"way1": "#2e7d32", "way2": "#1565c0", "way3": "#e65100", "msgs": "#6a1b9a", "review": "#9b1c1c"}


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

    tailored_resume = list((ROOT / "resume" / "tailored").glob(f"{job['id']}_*.pdf"))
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


if __name__ == "__main__":
    digests = build_all_digests()
    for d in digests:
        print(f"--- {d['job']['title']} @ {d['job']['company']} ---")
        print(d["body"])
