import argparse
import asyncio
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
import discovery_whatsapp  # noqa: E402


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


def run_whatsapp_leads_stage():
    leads, err = asyncio.run(discovery_whatsapp.run_whatsapp_discovery())
    if err:
        raise RuntimeError(f"whatsapp discovery errored: {err}")
    return f"{len(leads)} lead(s) found, queued for the next consolidated digest" if leads else "no leads found"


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
    "whatsapp_leads": run_whatsapp_leads_stage,
    "consolidated_digest": digest.send_consolidated_digest,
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
