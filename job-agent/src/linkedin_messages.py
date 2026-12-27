import asyncio
import json
import re
import sqlite3
from datetime import datetime

import llm_client
from mcp_linkedin_client import LinkedInMCPClient
from tailoring import load_master_resume
from unified_contacts import record_contact
from state import DB_PATH, preflight, log_run, trigger_backoff, clear_backoff, prevent_sleep

MAX_CONVERSATIONS = 20
_THREAD_URL_RE = re.compile(r"/messaging/thread/([^/]+)/?")

REPLY_DRAFT_PROMPT = """Draft a reply to this LinkedIn message, from the candidate's perspective.
Be direct and concise (under 150 words). Do not invent experience or facts not present in the
candidate's resume below. Include the candidate's portfolio link ({portfolio_url}) only if it's
genuinely relevant to this specific conversation (e.g. they asked about work samples) — don't force it in.

Conversation so far:
{thread_text}

Candidate name: {candidate_name}
Candidate resume (JSON — headline, career_summary, experience):
{resume_json}

Return ONLY the reply text, no preamble, no subject line.
"""


def _resume_summary(master_resume):
    return {
        "headline": master_resume["headline"],
        "career_summary": [b["text"] for b in master_resume["career_summary"]],
        "experience": [
            {"title": role["title"], "company": role["company"],
             "bullets": [b["text"] for b in role["bullets"]]}
            for role in master_resume["experience"]
        ],
    }


def _threads_from_inbox(inbox):
    """get_inbox's references.inbox mixes conversation/person/external
    entries — only kind=="conversation" carries a real
    /messaging/thread/<id>/ url, with the participant's name as text."""
    if not isinstance(inbox, dict):
        return []
    refs = inbox.get("references", {}).get("inbox", [])
    threads = []
    for ref in refs:
        if ref.get("kind") != "conversation":
            continue
        m = _THREAD_URL_RE.search(ref.get("url", ""))
        if m:
            threads.append({"thread_id": m.group(1), "name": ref.get("text", "Unknown")})
    return threads


def _profile_url_from_conversation(thread):
    """get_conversation's own references.conversation carries the
    participant's profile link as a kind=="person" entry."""
    if not isinstance(thread, dict):
        return None
    for ref in thread.get("references", {}).get("conversation", []):
        if ref.get("kind") == "person":
            url = ref.get("url", "")
            return f"https://www.linkedin.com{url}" if url.startswith("/") else url
    return None


def draft_reply(thread_text, master_resume):
    prompt = REPLY_DRAFT_PROMPT.format(
        thread_text=thread_text[:4000],
        candidate_name=master_resume["name"],
        resume_json=json.dumps(_resume_summary(master_resume)),
        portfolio_url=master_resume["contact"]["portfolio_url"],
    )
    return llm_client.complete(prompt).strip()


async def run_linkedin_message_review():
    """Reads recent LinkedIn inbox conversations, drafts a suggested reply
    per thread, and queues the result as a pending digest item — the
    consolidated_digest stage sends one combined email, not a separate one
    per source. Read-only on LinkedIn itself (get_inbox/get_conversation
    don't modify anything) — nothing is ever sent without you doing it
    yourself after reading the digest, same guardrail as everywhere else
    in this project."""
    remaining_budget = preflight("linkedin")
    master_resume = load_master_resume()
    calls_made = 0
    errors = None
    sections = []

    try:
        async with LinkedInMCPClient() as client:
            if client.calls_made >= remaining_budget:
                raise RuntimeError("no linkedin call budget remaining today")
            inbox = await client.get_inbox(limit=MAX_CONVERSATIONS)
            threads = _threads_from_inbox(inbox)

            for t in threads:
                if client.calls_made >= remaining_budget:
                    break
                thread = await client.get_conversation(thread_id=t["thread_id"])
                thread_text = (
                    thread.get("sections", {}).get("conversation", "")
                    if isinstance(thread, dict) else str(thread)
                )
                profile_url = _profile_url_from_conversation(thread)
                reply = draft_reply(thread_text, master_resume)
                sections.append(
                    f"From: {t['name']}\nProfile: {profile_url or 'n/a'}\nThread ID: {t['thread_id']}\n\n"
                    f"--- Thread ---\n{thread_text[:2000]}\n\n--- Suggested reply (not sent) ---\n{reply}"
                )
                record_contact(profile_url or f"linkedin_thread:{t['thread_id']}", t["name"], None, "job_outreach")

            calls_made = client.calls_made
        clear_backoff("linkedin")
    except Exception as e:
        errors = str(e)
        trigger_backoff("linkedin")
    finally:
        log_run(calls_made=calls_made, errors=errors, source="linkedin")

    if sections:
        content = f"{len(sections)} LinkedIn conversation(s) with a drafted reply — nothing sent.\n\n" + \
            "\n\n" + ("-" * 70 + "\n\n").join(sections)
        conn = sqlite3.connect(DB_PATH)
        conn.execute(
            "INSERT INTO pending_digest_items (section, content, created_at) VALUES (?, ?, ?)",
            ("linkedin_messages", content, datetime.now().isoformat()),
        )
        conn.commit()
        conn.close()

    return sections, errors


if __name__ == "__main__":
    with prevent_sleep():
        sections, err = asyncio.run(run_linkedin_message_review())
    if err:
        print(f"LinkedIn message review ended with error (backoff triggered): {err}")
    else:
        print(f"LinkedIn message review complete — {len(sections)} conversation(s) drafted, "
              f"queued for the next consolidated digest." if sections else
              "LinkedIn message review complete — nothing to report.")
