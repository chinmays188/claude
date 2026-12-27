import argparse
import asyncio
import os
import random
import sys
import time
from pathlib import Path

from dotenv import load_dotenv

ROOT = Path(__file__).resolve().parent.parent
load_dotenv(ROOT / "config" / ".env", override=True)

from state import (  # noqa: E402
    KillSwitchActive,
    DailyCeilingReached,
    BackoffActive,
    STAGES,
    load_config,
    preflight,
    new_run_id,
    start_stage,
    finish_stage,
    last_run_stage_status,
    most_recent_run_id,
    prevent_sleep,
)
import discovery  # noqa: E402
import discovery_posts  # noqa: E402
import discovery_naukri  # noqa: E402
import scoring  # noqa: E402
import tailoring  # noqa: E402
import contacts  # noqa: E402
import outreach  # noqa: E402
import digest  # noqa: E402
import company_outreach  # noqa: E402
import naukri_profile_touch  # noqa: E402
import naukri_nvites  # noqa: E402
import linkedin_messages  # noqa: E402
import sqlite3  # noqa: E402
from state import DB_PATH  # noqa: E402


def jitter_sleep():
    config = load_config()
    delay = random.randint(config["jitter_seconds_min"], config["jitter_seconds_max"])
    print(f"Jitter sleep: {delay}s")
    time.sleep(delay)


DISCOVERY_SOURCES = (
    ("linkedin jobs", discovery.run_discovery),
    ("linkedin posts", discovery_posts.run_discovery_posts),
    ("naukri", discovery_naukri.run_discovery_naukri),
)


def run_discovery_stage():
    """Discovery now means all 3 sources every run: LinkedIn job search,
    LinkedIn hiring posts, and Naukri — each already has its own
    preflight/backoff/ceiling isolation (discovery_posts shares LinkedIn's
    budget with discovery.py; naukri has its own), so one source's failure
    (e.g. an expired Naukri session) doesn't block the other two — the
    stage only fails outright if every source fails."""
    successes, failures = [], []
    for name, fn in DISCOVERY_SOURCES:
        try:
            new_jobs, err = asyncio.run(fn())
            if err:
                failures.append(f"{name}: {err}")
            else:
                successes.append(f"{name}: {len(new_jobs)} new")
        except Exception as e:
            failures.append(f"{name}: {e}")

    summary = "; ".join(successes) if successes else "no sources succeeded"
    if failures:
        summary += " | failed: " + "; ".join(failures)
    if not successes and failures:
        raise RuntimeError(summary)
    return summary


def run_scoring_stage():
    scored, rejected, failed = scoring.run_scoring()
    return f"{len(scored)} passed threshold, {len(rejected)} rejected, {len(failed)} failed to score"


def run_tailoring_stage():
    # Only generates diffs + emails them for review; no PDF is rendered here.
    # A human must run `python3 tailoring.py --approve <job_id>` (or
    # --approve-all) before contacts/outreach/digest have any 'tailored'
    # jobs to work with — those stages will simply find nothing to do until
    # that happens, which is expected, not a failure.
    pending = tailoring.run_tailoring()
    return f"{len(pending)} resume diff(s) generated and sent for review — approve before contacts/digest can proceed"


def run_contacts_stage():
    contact_results, err = asyncio.run(contacts.run_contact_discovery())
    if err:
        raise RuntimeError(f"contact discovery errored: {err}")
    return f"processed {len(contact_results)} companies"


def run_outreach_digest_stage():
    # No email sent here — content is built fresh by the consolidated_digest
    # stage from the DB (jobs.status='tailored'), so nothing is lost if this
    # stage's own process is interrupted before the final send.
    n_drafted = outreach.run_outreach_drafting()
    return f"{n_drafted} messages drafted — queued for the next consolidated digest"


def run_company_outreach_stage():
    results, n_drafted, err = asyncio.run(company_outreach.run_company_outreach())
    if err:
        raise RuntimeError(f"company outreach errored: {err}")
    return f"{len(results)} target companies attempted, {n_drafted} message(s) drafted"


def run_naukri_profile_touch_stage():
    summary, err = asyncio.run(naukri_profile_touch.run_profile_touch())
    if err:
        raise RuntimeError(f"profile touch errored: {err}")
    return summary


def run_naukri_nvites_stage():
    report, err = asyncio.run(naukri_nvites.run_nvite_review())
    if err:
        raise RuntimeError(f"nvite review errored: {err}")
    return "nvite report queued for the next consolidated digest" if report else "no nvites to report"


def run_linkedin_messages_stage():
    sections, err = asyncio.run(linkedin_messages.run_linkedin_message_review())
    if err:
        raise RuntimeError(f"linkedin message review errored: {err}")
    return f"{len(sections)} conversation(s) drafted, queued for the next consolidated digest" if sections else "no messages to report"


def _h(text):
    """HTML-escape, preserving line breaks as <br>."""
    import html as _html_mod
    return _html_mod.escape(str(text or "")).replace("\n", "<br>")


_CARD_STYLE = ("background:#ffffff;border:1px solid #e3e3ea;border-radius:10px;"
               "padding:16px 18px;margin:12px 0;box-shadow:0 1px 2px rgba(0,0,0,0.04);")
_STEP_LABEL_STYLE = ("display:inline-block;font-size:11px;font-weight:700;letter-spacing:.03em;"
                     "text-transform:uppercase;color:#fff;border-radius:4px;padding:2px 8px;margin-bottom:6px;")
_SECTION_COLORS = {"way1": "#2e7d32", "way2": "#1565c0", "way3": "#e65100", "msgs": "#6a1b9a"}


def _html_section(title, color, count, inner_html):
    return (
        f'<div style="margin:28px 0;">'
        f'<div style="display:flex;align-items:center;gap:10px;border-bottom:2px solid {color};padding-bottom:8px;margin-bottom:4px;">'
        f'<h2 style="margin:0;font-size:16px;color:{color};">{_h(title)}</h2>'
        f'<span style="background:{color};color:#fff;font-size:11px;font-weight:700;border-radius:999px;padding:2px 9px;">{count}</span>'
        f'</div>'
        f'{inner_html}</div>'
    )


def _step_label(text, color):
    return f'<span style="{_STEP_LABEL_STYLE}background:{color};">{_h(text)}</span>'


def run_consolidated_digest_stage():
    """One email across all 3 ways, instead of a separate send per source —
    per explicit user decision. Builds fresh from the DB each time, so a
    stage that ran on an earlier, interrupted invocation still gets picked
    up here rather than silently lost."""
    gmail_address = os.environ.get("GMAIL_ADDRESS")
    gmail_app_password = os.environ.get("GMAIL_APP_PASSWORD")
    if not (gmail_address and gmail_app_password):
        return "GMAIL not configured — digest built but not sent"

    sections = []       # plain-text fallback
    html_sections = []  # real HTML
    resume_paths = []

    job_digests = digest.build_all_digests()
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
                f'<div style="{_CARD_STYLE}">'
                f'<div style="display:flex;justify-content:space-between;align-items:baseline;flex-wrap:wrap;gap:6px;">'
                f'<div><strong style="font-size:15px;">{_h(job["title"])}</strong>'
                f'<div style="color:#555;font-size:13px;">{_h(job["company"])} &middot; {_h(job["location"])}</div></div>'
                f'<span style="background:#eef4fc;color:{_SECTION_COLORS["way2"]};font-size:12px;font-weight:700;'
                f'border-radius:999px;padding:2px 10px;white-space:nowrap;">Relevance {job["relevance_score"]:.2f}</span>'
                f'</div>'
                f'<div style="margin-top:6px;"><a href="{_h(job["job_url"])}" style="font-size:13px;">View job posting &rarr;</a></div>'
                f'<div style="color:#555;font-size:13px;margin-top:6px;font-style:italic;">{_h(job["relevance_reason"] or "")}</div>'
                f'<div style="margin-top:10px;padding-top:10px;border-top:1px solid #eee;white-space:pre-wrap;font-size:13px;">{_h(contacts_part)}</div>'
                f'</div>'
            )
        html_sections.append(_html_section(
            "Way 2 — Job Digest", _SECTION_COLORS["way2"], len(job_digests), "".join(job_cards)))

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
                f'<div style="{_CARD_STYLE}">'
                f'<strong style="font-size:15px;">{_h(c["company"])}</strong>'
                f'<div style="color:#555;font-size:13px;">{_h(c["name"])} &middot; {_h(c["title"])}</div>'
                f'<div style="margin-top:2px;"><a href="{_h(c["profile_url"])}" style="font-size:13px;">View profile &rarr;</a></div>'
                f'<div style="margin-top:10px;padding-top:10px;border-top:1px solid #eee;">'
                f'{_step_label("Step 1 · send first", _SECTION_COLORS["way1"])}'
                f'<div style="font-size:13px;white-space:pre-wrap;">{_h(c.get("connection_note") or "n/a")}</div></div>'
                f'<div style="margin-top:10px;">'
                f'{_step_label("Step 2 · after they accept", "#777")}'
                f'<div style="font-size:13px;white-space:pre-wrap;">{_h(c["message_draft"])}</div></div>'
                f'</div>'
            )
        sections.append("\n".join(lines))
        html_sections.append(_html_section(
            "Way 1 — Proactive Company Outreach", _SECTION_COLORS["way1"], len(company_rows), "".join(contact_cards)))

    nvite_rows = conn.execute(
        "SELECT id, content FROM pending_digest_items WHERE section = 'naukri_nvites' AND sent = 0"
    ).fetchall()
    if nvite_rows:
        sections.append("=== WAY 3: NAUKRI NVITES ===\n" + "\n\n".join(r["content"] for r in nvite_rows))
        html_sections.append(_html_section(
            "Way 3 — Naukri NVites", _SECTION_COLORS["way3"], len(nvite_rows),
            "".join(f'<div style="{_CARD_STYLE}font-size:13px;white-space:pre-wrap;">{_h(r["content"])}</div>' for r in nvite_rows)))

    message_rows = conn.execute(
        "SELECT id, content FROM pending_digest_items WHERE section = 'linkedin_messages' AND sent = 0"
    ).fetchall()
    if message_rows:
        sections.append("=== LINKEDIN MESSAGES ===\n" + "\n\n".join(r["content"] for r in message_rows))
        html_sections.append(_html_section(
            "LinkedIn Messages", _SECTION_COLORS["msgs"], len(message_rows),
            "".join(f'<div style="{_CARD_STYLE}font-size:13px;white-space:pre-wrap;">{_h(r["content"])}</div>' for r in message_rows)))

    if not sections:
        conn.close()
        return "nothing pending — no digest sent"

    subject = f"[Job Agent Digest] {len(job_digests)} job(s), {len(company_rows)} company contact(s)"
    body = "\n\n\n".join(sections)

    def _stat_pill(n, label):
        return (f'<div style="text-align:center;flex:1;min-width:70px;">'
                f'<div style="font-size:20px;font-weight:700;">{n}</div>'
                f'<div style="font-size:11px;color:#666;text-transform:uppercase;letter-spacing:.03em;">{_h(label)}</div>'
                f'</div>')

    summary_html = (
        '<div style="background:#f3f5fa;border-radius:10px;padding:16px 18px;margin-bottom:22px;">'
        f'<div style="display:flex;flex-wrap:wrap;gap:8px;">'
        f'{_stat_pill(len(job_digests), "jobs tailored")}'
        f'{_stat_pill(len(company_rows), "company drafts")}'
        f'{_stat_pill(len(nvite_rows), "nvite reports")}'
        f'{_stat_pill(len(message_rows), "linkedin replies")}'
        '</div>'
        '<div style="font-size:12px;color:#666;text-align:center;margin-top:10px;border-top:1px solid #e0e3eb;padding-top:8px;">'
        'Nothing below is sent until you approve it.</div>'
        '</div>'
    )
    html_body = (
        '<div style="font-family:-apple-system,Helvetica,Arial,sans-serif;max-width:680px;'
        'margin:0 auto;color:#1a1a1a;background:#ffffff;">'
        '<div style="background:#1a1a2e;color:#fff;padding:20px 22px;border-radius:10px 10px 0 0;">'
        '<h1 style="margin:0;font-size:18px;">Job Agent — Daily Digest</h1></div>'
        f'<div style="padding:20px 16px;">{summary_html}{"".join(html_sections)}</div>'
        '</div>'
    )

    digest.send_digest_email(subject, body, resume_paths, gmail_address, gmail_app_password,
                              load_config()["digest_email_to"], html_body=html_body)

    for d in job_digests:
        digest.mark_digested(d["job"]["id"])
    if company_rows:
        conn.execute(
            "UPDATE company_contacts SET send_status = 'sent' WHERE id IN ({})".format(
                ",".join(str(dict(r)["id"]) for r in company_rows)
            )
        )
        conn.commit()
    digest_item_ids = [r["id"] for r in nvite_rows] + [r["id"] for r in message_rows]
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
            f"{len(nvite_rows)} nvite report(s)")


STAGE_RUNNERS = {
    "discovery": run_discovery_stage,
    "scoring": run_scoring_stage,
    "tailoring": run_tailoring_stage,
    "contacts": run_contacts_stage,
    "outreach_digest": run_outreach_digest_stage,
    "company_outreach": run_company_outreach_stage,
    "naukri_profile_touch": run_naukri_profile_touch_stage,
    "naukri_nvites": run_naukri_nvites_stage,
    "linkedin_messages": run_linkedin_messages_stage,
    "consolidated_digest": run_consolidated_digest_stage,
}


def hand_off_to_stage(run_id, stage_name, stage_index):
    """Run one stage under a state-tracked handoff: mark running, execute,
    record completed/skipped/failed. Raises on failure so the planner can
    stop the chain."""
    print(f"Stage {stage_index}/{len(STAGES)}: {stage_name}")
    stage_run_id = start_stage(run_id, stage_name)
    try:
        summary = STAGE_RUNNERS[stage_name]()
        if summary is None:
            finish_stage(stage_run_id, "skipped", result_summary="ANTHROPIC_API_KEY not set")
            print("  skipped: ANTHROPIC_API_KEY not set")
        else:
            finish_stage(stage_run_id, "completed", result_summary=summary)
            print(f"  {summary}")
    except Exception as e:
        finish_stage(stage_run_id, "failed", error=str(e))
        print(f"  failed: {e}")
        raise


def run(resume_run_id=None):
    try:
        preflight()
    except (KillSwitchActive, DailyCeilingReached, BackoffActive) as e:
        print(f"Run skipped: {e}")
        sys.exit(0)

    if resume_run_id:
        run_id = resume_run_id
        prior = last_run_stage_status(run_id)
        stages_to_run = [s for s in STAGES if prior.get(s) != "completed"]
        print(f"Resuming run {run_id} from stage(s): {', '.join(stages_to_run) or '(none — already complete)'}")
    else:
        run_id = new_run_id()
        stages_to_run = STAGES
        jitter_sleep()

    print(f"Run ID: {run_id}")

    failed_stages = []
    with prevent_sleep():
        for stage_name in stages_to_run:
            stage_index = STAGES.index(stage_name) + 1
            try:
                hand_off_to_stage(run_id, stage_name, stage_index)
            except Exception as e:
                # Stages are mostly independent side-pipelines (company
                # outreach, Naukri touch/Nvites, the final consolidated
                # digest) that don't depend on each other succeeding —
                # observed live 2026-12-27: Naukri's daily ceiling being
                # exhausted at stage 8 used to hard-stop the run, which
                # blocked stage 9 (consolidated_digest) from ever sending
                # content that had nothing to do with Naukri at all.
                # Record the failure and keep going instead.
                failed_stages.append((stage_name, str(e)))

    if failed_stages:
        print("Run finished with failed stage(s):")
        for name, err in failed_stages:
            print(f"  - {name}: {err}")
        print(f"Resume a specific stage later with: python3 orchestrator.py --resume {run_id}")
    else:
        print("Run complete.")


if __name__ == "__main__":
    parser = argparse.ArgumentParser()
    parser.add_argument("--resume", nargs="?", const="__last__", default=None,
                         help="Resume a run: pass a run_id, or omit the value to resume the most recent run")
    args = parser.parse_args()

    resume_id = args.resume
    if resume_id == "__last__":
        resume_id = most_recent_run_id()
        if not resume_id:
            print("No previous run found to resume.")
            sys.exit(1)

    run(resume_run_id=resume_id)
