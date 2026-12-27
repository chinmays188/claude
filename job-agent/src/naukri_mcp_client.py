import os
import re
from pathlib import Path

from mcp import ClientSession, StdioServerParameters
from mcp.client.stdio import stdio_client

from mcp_linkedin_client import parse_tool_result  # reused as-is

VENDOR_DIR = Path(__file__).resolve().parent.parent / "vendor" / "naukri-career-mcp" / "python"
VENDOR_PYTHON = VENDOR_DIR / ".venv" / "bin" / "python"
VENDOR_CONFIG = VENDOR_DIR / "naukri_mcp_config.json"

SERVER_PARAMS = StdioServerParameters(
    command=str(VENDOR_PYTHON),
    args=["-m", "naukri_mcp.server"],
    cwd=str(VENDOR_DIR),
    env={**os.environ, "NAUKRI_MCP_CONFIG": str(VENDOR_CONFIG)},
)


# Each result entry in naukri_search_jobs's text report looks like:
#   1. <Title> at <Company>
#   [optional rating line, e.g. "3.72.6K Reviews" — only present for some companies]
#      📍 <location> | 💼 <experience> | 💰 <salary>
#      🔗 <url>
_ENTRY_HEADER_RE = re.compile(r"^\d+\.\s+(.+?)\s+at\s+(.+)$")
_DETAIL_LINE_RE = re.compile(
    r"📍\s*(?P<location>.*?)\s*\|\s*💼\s*(?P<experience>.*?)\s*\|\s*💰\s*(?P<salary>.*?)\s*$"
)
_URL_LINE_RE = re.compile(r"🔗\s*(\S+)")


def _parse_search_jobs_text(text):
    lines = [ln.strip() for ln in text.splitlines() if ln.strip()]
    jobs = []
    current = None
    for line in lines:
        header = _ENTRY_HEADER_RE.match(line)
        if header:
            if current and current.get("url"):
                jobs.append(current)
            current = {"title": header.group(1), "company": header.group(2)}
            continue
        if current is None:
            continue
        detail = _DETAIL_LINE_RE.search(line)
        if detail:
            current["location"] = detail.group("location")
            current["experience"] = detail.group("experience")
            current["salary"] = detail.group("salary")
            continue
        url_match = _URL_LINE_RE.search(line)
        if url_match:
            current["url"] = url_match.group(1)
    if current and current.get("url"):
        jobs.append(current)
    return jobs


class NaukriMCPClient:
    """Thin wrapper around the naukri-career-mcp stdio server, mirroring
    LinkedInMCPClient's interface — a separate venv/process per the same
    isolation pattern already used for the LinkedIn MCP server.

    Every call_tool() invocation counts as one MCP call against this
    source's own daily ceiling — callers must check budget via
    state.preflight("naukri") before use and track call counts via
    self.calls_made."""

    def __init__(self):
        self.calls_made = 0
        self._session = None
        self._stdio_ctx = None

    async def __aenter__(self):
        self._stdio_ctx = stdio_client(SERVER_PARAMS)
        read, write = await self._stdio_ctx.__aenter__()
        self._session = ClientSession(read, write)
        await self._session.__aenter__()
        await self._session.initialize()
        return self

    async def __aexit__(self, exc_type, exc, tb):
        await self._session.__aexit__(exc_type, exc, tb)
        await self._stdio_ctx.__aexit__(exc_type, exc, tb)

    async def call(self, tool_name: str, arguments: dict):
        result = await self._session.call_tool(tool_name, arguments)
        self.calls_made += 1
        return parse_tool_result(result)

    async def search_jobs(self, keywords: list[str], location: str | None = None,
                           posted_within_days: int = 1, limit: int = 50):
        """Returns a list of {title, company, location, experience, salary, url}
        dicts, parsed from naukri_search_jobs's formatted-text response —
        it returns a human-readable report, not structured JSON (confirmed
        2026-12-27; every job entry has no jobId field, hence naukri_dedup)."""
        args = {"keywords": keywords, "posted_within_days": posted_within_days, "limit": limit}
        if location:
            args["location"] = location
        result = await self.call("naukri_search_jobs", args)
        if not isinstance(result, str):
            return result
        return _parse_search_jobs_text(result)

    async def get_job_details(self, job_url: str):
        return await self.call("naukri_get_job_details", {"job_url": job_url})

    async def get_profile(self):
        """Returns the parsed profile dict (name, headline, skills,
        experience, education, projects, resume_file, ...)."""
        return await self.call("naukri_get_profile", {})

    async def update_headline(self, new_headline: str, confirm: bool):
        return await self.call("naukri_update_headline", {"new_headline": new_headline, "confirm": confirm})

    async def review_nvites(self, max_items: int = 80, only_unread: bool = False, check_match_score: bool = True):
        """Read-only on Naukri (only marks invite cards as read, never
        applies/declines) — returns the human-readable action-list report
        as text; nothing is ever sent without a separate, explicit send."""
        return await self.call("naukri_review_nvites", {
            "max_items": max_items, "only_unread": only_unread, "check_match_score": check_match_score,
        })
