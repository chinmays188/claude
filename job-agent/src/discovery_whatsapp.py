import json
import sqlite3
from datetime import datetime

import llm_client
from whatsapp_mcp_client import WhatsAppMCPClient
from state import DB_PATH, log_run, preflight, trigger_backoff, clear_backoff

# Groups the user has explicitly named as worth scanning — never add one here
# by guessing from a chat's name. Ask first, same as these two were asked.
WATCHED_GROUPS = {
    "Core Consulting - SPJIMR": "120363285559514386@g.us",
    "School of Product Management Group 1": "120363411273385071@g.us",
}

# search_messages batches every keyword into one decrypt pass per chat (its
# own docs: "the cost is paid once for all of them") — so this list costs
# one call per watched group, not one per keyword.
_LEAD_KEYWORDS = [
    "hiring", "opening", "openings", "opportunity", "referral", "vacancy",
    "JD", "job description", "apply", "position",
]

# Keyword search alone over-matches (e.g. "position" in an unrelated
# sentence) — this judges each hit against the actual JD-style bar the rest
# of the pipeline uses, rather than surfacing every keyword hit as a lead.
JUDGE_PROMPT = """These are WhatsApp messages from a group chat that matched job-related keywords.
Most groups mix genuine hiring posts/referral asks with unrelated chatter that happens to contain one
of those words. For each message, decide if it's a REAL job opportunity or referral lead — someone
sharing an opening, asking for referrals, pointing to a JD or application link, something genuinely
actionable for a job seeker — not generic career chat, a question about someone else's job, or an
unrelated use of the word.

Messages (one per line, already in "[timestamp] chat | sender: text" form):
{messages_json}

Return ONLY a JSON array, one entry per message IN THE SAME ORDER, each:
{{"is_lead": true or false, "summary": "<if is_lead: one line — what's offered/asked, company/role if
  mentioned, who posted it. If not: empty string>"}}
"""


def _parse_search_hits(result):
    """search_messages's text output groups hits under '## keyword (N matches)'
    headers, with lines like '[timestamp] chat_name | sender: body' — the
    same message often matches multiple keywords, so dedupe by the full
    line (timestamp+sender+body together are already a strong enough key)."""
    if not isinstance(result, str):
        return []
    seen = set()
    messages = []
    for line in result.splitlines():
        line = line.strip()
        if not line.startswith("["):
            continue
        if line in seen:
            continue
        seen.add(line)
        messages.append(line)
    return messages


def judge_leads(messages):
    """Advisory-only classification — fails soft (returns no leads from this
    batch) rather than crash the whole scan on a bad/unparseable response,
    same pattern as generate_positioning_pointers elsewhere in this project."""
    if not messages:
        return []
    prompt = JUDGE_PROMPT.format(messages_json=json.dumps(messages))
    try:
        text_block = llm_client.complete(prompt).strip()
        if text_block.startswith("```"):
            text_block = text_block.split("\n", 1)[1].rsplit("```", 1)[0]
        judged = json.loads(text_block)
        if not isinstance(judged, list) or len(judged) != len(messages):
            return []
    except (RuntimeError, json.JSONDecodeError, IndexError):
        return []
    return [
        {"message": m, "summary": j.get("summary", "")}
        for m, j in zip(messages, judged) if j.get("is_lead")
    ]


async def run_whatsapp_discovery():
    """Read-only scan of explicitly user-named WhatsApp groups for job
    leads. Queues findings into pending_digest_items (same pattern as
    naukri_nvites/linkedin_messages) rather than the jobs table — these are
    informal leads/referral-asks, not structured postings ready for resume
    tailoring. The underlying MCP server has no send/edit/delete tools at
    all (verified by reading its source), so there is no outreach-approval
    guardrail needed here — it genuinely cannot act on WhatsApp, only read."""
    remaining_budget = preflight("whatsapp")
    calls_made = 0
    errors = None
    all_leads = []

    try:
        async with WhatsAppMCPClient() as client:
            for group_name, jid in WATCHED_GROUPS.items():
                if client.calls_made >= remaining_budget:
                    break
                result = await client.search_messages(queries=_LEAD_KEYWORDS, chat=jid, limit=30)
                messages = _parse_search_hits(result)
                for lead in judge_leads(messages):
                    lead["group"] = group_name
                    all_leads.append(lead)
            calls_made = client.calls_made
        clear_backoff("whatsapp")
    except Exception as e:
        errors = str(e)
        trigger_backoff("whatsapp")
    finally:
        log_run(calls_made=calls_made, errors=errors, source="whatsapp")

    if all_leads:
        lines = [f"{len(all_leads)} potential job lead(s) found in watched WhatsApp groups — read-only, nothing sent.\n"]
        for lead in all_leads:
            lines.append(f"[{lead['group']}] {lead['summary']}")
            lines.append(f"  {lead['message']}")
            lines.append("")
        content = "\n".join(lines)
        conn = sqlite3.connect(DB_PATH)
        conn.execute(
            "INSERT INTO pending_digest_items (section, content, created_at) VALUES (?, ?, ?)",
            ("whatsapp_leads", content, datetime.now().isoformat()),
        )
        conn.commit()
        conn.close()

    return all_leads, errors


if __name__ == "__main__":
    import asyncio
    leads, err = asyncio.run(run_whatsapp_discovery())
    if err:
        print(f"WhatsApp discovery ended with error (backoff triggered): {err}")
    else:
        print(f"WhatsApp discovery complete — {len(leads)} lead(s) found, queued for the next consolidated digest."
              if leads else "WhatsApp discovery complete — nothing found.")
