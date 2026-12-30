import asyncio
import re
import sqlite3

from mcp_linkedin_client import LinkedInMCPClient
from discovery import company_names_match
from state import DB_PATH, load_config, log_run, preflight, trigger_backoff, clear_backoff, prevent_sleep

# Checked in this order — more specific phrases (e.g. "product manager")
# must be checked before generic ones ("manager") they're a substring of,
# or the generic hint always wins and the specific category is unreachable.
PRIORITY_TITLE_HINTS = {
    "same_title_peer": ["product manager"],
    "recruiter_ta": ["recruit", "talent acquisition", "ta "],
    "function_leadership": ["vp", "vice president", "director"],
    "hiring_manager": ["manager", "lead", "head"],
}

# Keywords that make a contact's title more relevant to *this specific job*,
# beyond just its category — same style of signal as scoring.py's
# auto_include_keywords, reused here to break ties within a category instead
# of taking whoever LinkedIn happened to list first.
_RELEVANCE_KEYWORDS = [
    r"\bai\b", "agentic", "conversational ai", "voice ai", r"\bcx\b",
    "customer experience", "product",
]

_COMPANY_SLUG_RE = re.compile(r"/company/([^/?#]+)/?")
_PERSON_USERNAME_RE = re.compile(r"/in/([^/?#]+)/?")

# Employee cards on the /people/ "People you may know" widget repeat as:
#   <Name>
#   [2nd degree connection / ...connection lines]
#   <Title>
#   [mutual connections line]
#   Connect|Follow
_CONNECTION_DEGREE_LINE = re.compile(r"connection|^[·•]?\s*\d+(st|nd|rd|th)$", re.IGNORECASE)
_MUTUAL_LINE = re.compile(r"mutual connection|is a mutual|followers", re.IGNORECASE)
_ACTION_LINE = re.compile(r"^(Connect|Follow|Message)$", re.IGNORECASE)

# search_people cards anchor on a "Current: <role> at <company>" line, which
# never appears for mutual-connection mentions swept into the same
# references list — the only reliable way to tell a real candidate card
# apart from a name-drop.
_CURRENT_LINE_RE = re.compile(r"^Current:\s*(.+?)\s+at\s+(.+)$", re.IGNORECASE)

# A parsed title that looks like noise rather than a real job title —
# guards against silently inserting garbage if LinkedIn's page layout shifts
# under the positional parser.
_NOISE_TITLE_RE = re.compile(
    r"^(connect|follow|message|\d+[\w\s]*followers?|past:|current:)",
    re.IGNORECASE,
)

# Matches "SP Jain", "S P Jain", "SPJIMR" regardless of internal spacing —
# used to give preference to fellow alumni per explicit user request.
_SPJIMR_RE = re.compile(r"\bs\.?\s*p\.?\s*jain\b|\bspjimr\b", re.IGNORECASE)


def classify_contact(title: str) -> str:
    title_lower = (title or "").lower()
    for category, hints in PRIORITY_TITLE_HINTS.items():
        if any(hint in title_lower for hint in hints):
            return category
    return "other"


def is_valid_title(title, name):
    """Reject parsed titles that look like noise instead of a real job
    title — makes a LinkedIn layout change show up as fewer/skipped
    contacts (visible) rather than garbage titles inserted silently."""
    if not title or not title.strip():
        return False
    if title.strip().lower() == (name or "").strip().lower():
        return False
    if _NOISE_TITLE_RE.match(title.strip()):
        return False
    return True


def relevance_score(title):
    """Count of relevance keywords matched in a title — used to break ties
    within a priority category (e.g. prefer an 'AI Product Manager' title
    over a generic 'Product Manager' when both are same_title_peer)."""
    title_lower = (title or "").lower()
    return sum(1 for pattern in _RELEVANCE_KEYWORDS if re.search(pattern, title_lower))


def rank_contacts(people, priority_order, max_contacts):
    ranked = []
    for category in priority_order:
        matches = [p for p in people if classify_contact(p.get("title", "")) == category]
        matches.sort(key=lambda p: relevance_score(p.get("title", "")), reverse=True)
        ranked.extend(matches)
        if len(ranked) >= max_contacts:
            break
    return ranked[:max_contacts]


# How many extra candidates beyond max_contacts to fetch full profiles for,
# so a 1st-degree connection or an SPJIMR alum sitting just outside the
# original top-N can still be promoted ahead of a colder stranger — bounds
# the extra MCP-call cost of the warm-path preference below to a small,
# predictable number per company rather than profiling every candidate.
EXTRA_CANDIDATES_FOR_PRIORITY = 3


def _has_spjimr_education(profile):
    if not isinstance(profile, dict):
        return False
    education = profile.get("sections", {}).get("education", "")
    return bool(_SPJIMR_RE.search(education or ""))


async def finalize_contacts(client, people, priority_order, max_contacts, remaining_budget):
    """Replaces the old pattern of ranking then fetching a profile per
    final pick — ranks over a slightly wider pool, fetches each candidate's
    profile (same call every caller already made), and promotes existing
    1st-degree connections and SPJIMR alumni ahead of the rest before
    trimming to max_contacts. Per explicit user request: prefer warm paths
    (an actual connection, a fellow alum) over cold outreach to a stranger
    wherever one is available, in both Way 1 and Way 2."""
    pool = rank_contacts(people, priority_order, max_contacts + EXTRA_CANDIDATES_FOR_PRIORITY)
    enriched = []
    for person in pool:
        if client.calls_made >= remaining_budget:
            break
        profile = await client.get_person_profile(linkedin_username=person["linkedin_username"])
        person["detail"] = profile
        person["is_spjimr"] = _has_spjimr_education(profile)
        enriched.append(person)

    # Stable sort — within each (is_connection, is_spjimr) group, the
    # original category/relevance order from rank_contacts is preserved.
    enriched.sort(key=lambda p: (not p.get("is_connection", False), not p.get("is_spjimr", False)))
    return enriched[:max_contacts]


def insert_contact(conn, job_id, contact, rank):
    conn.execute(
        """INSERT INTO contacts (job_id, name, title, profile_url, rank, send_status)
           VALUES (?, ?, ?, ?, ?, 'draft')""",
        (job_id, contact.get("name"), contact.get("title"), contact.get("profile_url"), rank),
    )
    conn.commit()


def resolve_company_slug(search_result):
    """First company reference from search_companies() is the best-guess
    page — verified against the real company name in a later step via
    get_company_profile, since LinkedIn's own search ranking is not
    guaranteed to put the right company first (subsidiaries, similarly
    named companies)."""
    if not isinstance(search_result, dict):
        return None
    refs = search_result.get("references", {}).get("search_results", [])
    for ref in refs:
        if ref.get("kind") == "company":
            m = _COMPANY_SLUG_RE.search(ref.get("url", ""))
            if m:
                return m.group(1)
    return None


def verify_company_and_get_urn(profile_result, expected_company_name):
    """Returns (verified: bool, company_urn: str | None). Checks the
    resolved slug's About page against the job's company name before
    trusting it for employee/contact lookups — and extracts the numeric
    company URN (needed for search_people's current_company filter) along
    the way, since both come from the same call."""
    if not isinstance(profile_result, dict):
        return False, None
    about_text = profile_result.get("sections", {}).get("about", "")
    first_line = next((ln.strip() for ln in about_text.splitlines() if ln.strip()), "")
    verified = company_names_match(first_line, expected_company_name)

    urn = None
    for ref in profile_result.get("references", {}).get("about", []):
        if ref.get("kind") == "company_urn":
            urn = ref.get("value")
            break
    return verified, urn


def parse_employee_titles(text):
    """Pull the title line that follows each name's connection-degree line(s)
    on the /people/ "People you may know" section, in DOM order."""
    lines = [ln.strip() for ln in text.splitlines() if ln.strip()]
    titles = []
    i = 0
    while i < len(lines):
        if _CONNECTION_DEGREE_LINE.search(lines[i]) and not _ACTION_LINE.match(lines[i]):
            j = i + 1
            while j < len(lines) and _CONNECTION_DEGREE_LINE.search(lines[j]):
                j += 1
            if j < len(lines) and not _MUTUAL_LINE.search(lines[j]) and not _ACTION_LINE.match(lines[j]):
                titles.append(lines[j])
            i = j
        else:
            i += 1
    return titles


def parse_employees_from_widget(employees_result):
    """references["employees"] gives clean (name, username) pairs in DOM
    order; pair them positionally with titles parsed from the scraped text.
    This is LinkedIn's "People you may know" widget, not a full employee
    directory — coverage is inherently spotty (0 results is common)."""
    if not isinstance(employees_result, dict):
        return []
    refs = employees_result.get("references", {}).get("employees", [])
    person_refs = [r for r in refs if r.get("kind") == "person"]
    text = employees_result.get("sections", {}).get("employees", "")
    titles = parse_employee_titles(text)

    if len(person_refs) != len(titles):
        # The two lists are parsed independently and paired purely by
        # position — if one parse misses an entry (common: a layout quirk
        # drops one title), every pairing after that point silently shifts,
        # attaching a real person's name to someone else's title/company.
        # Observed 2026-12-27: an unrelated "Music Director & Producer"
        # title attached to a company-employee search result this way.
        # Safer to distrust the whole batch and let the caller fall back
        # to search_people than ship a misaligned pair.
        return []

    people = []
    for ref, title in zip(person_refs, titles):
        if not is_valid_title(title, ref.get("text", "")):
            continue
        m = _PERSON_USERNAME_RE.search(ref.get("url", ""))
        if not m:
            continue
        people.append({
            "name": ref.get("text", ""),
            "title": title,
            "linkedin_username": m.group(1),
            "profile_url": f"https://www.linkedin.com/in/{m.group(1)}/",
        })
    return people


def parse_people_from_search(search_result):
    """search_people results mix real candidate cards with mutual-connection
    name-drops in the same references list — anchor on each card's
    "Current: <role> at <company>" line (unique to real candidates) to tell
    them apart, and use that line as the title since it's a real job title,
    not the free-text headline tagline above it."""
    if not isinstance(search_result, dict):
        return []
    text = search_result.get("sections", {}).get("search_results", "")
    refs = search_result.get("references", {}).get("search_results", [])
    person_by_name = {}
    for ref in refs:
        if ref.get("kind") == "person":
            m = _PERSON_USERNAME_RE.search(ref.get("url", ""))
            if m:
                person_by_name.setdefault(ref.get("text", ""), m.group(1))

    lines = [ln.strip() for ln in text.splitlines() if ln.strip()]
    people = []
    current_name = None
    for line in lines:
        m = _CURRENT_LINE_RE.match(line)
        if m:
            title, company = m.group(1).strip(), m.group(2).strip()
            if current_name and is_valid_title(title, current_name):
                username = person_by_name.get(current_name)
                if username:
                    people.append({
                        "name": current_name,
                        "title": f"{title} at {company}",
                        "linkedin_username": username,
                        "profile_url": f"https://www.linkedin.com/in/{username}/",
                    })
            current_name = None
        elif line in person_by_name:
            current_name = line
    return people


def _about_excerpt(profile_result):
    """A short, real excerpt of the company's own About text — grounds
    outreach drafts in what the company actually says about itself
    instead of letting the LLM fabricate generic "challenges"."""
    if not isinstance(profile_result, dict):
        return ""
    about = profile_result.get("sections", {}).get("about", "")
    return about[:1500]


async def _tag_connections(client, people, urn, remaining_budget):
    """Flags each person with is_connection=True if they're already a
    1st-degree LinkedIn connection — per explicit user request to prefer
    warm paths over cold outreach in both Way 1 and Way 2. One extra
    search_people call per company (network=["F"] is LinkedIn's own
    1st-degree filter, per the tool's own convention — not yet confirmed
    against a real company urn at the time this was written, so this is
    wrapped defensively: any error here just means no connection boost
    this round, not a broken contact-discovery run).
    Best-effort: on no urn or exhausted budget, everyone is just tagged
    not-a-connection rather than blocking contact discovery entirely."""
    first_degree_usernames = set()
    if urn and client.calls_made < remaining_budget:
        try:
            first_degree_result = await client.search_people(
                keywords="Product Manager", current_company=urn, network=["F"],
            )
        except RuntimeError:
            first_degree_result = None
        first_degree_usernames = {
            p["linkedin_username"] for p in parse_people_from_search(first_degree_result)
        }
    for p in people:
        p["is_connection"] = p["linkedin_username"] in first_degree_usernames
    return people


async def find_company_contacts(client, job, remaining_budget):
    """Resolve + verify the company, then try the People-you-may-know widget
    first (cheap) and fall back to search_people (broader coverage, needs
    the company URN) if the widget returns nothing.

    Returns (people, status, reason, about_excerpt) — status matches
    jobs.contact_search_status so the caller can persist why a job had no
    contacts, not just that it did. about_excerpt is "" whenever we never
    got far enough to fetch the company's profile."""
    search_result = await client.search_companies(keywords=job["company"])
    slug = resolve_company_slug(search_result)
    if not slug:
        return [], "company_unverified", f"could not find a LinkedIn company page for '{job['company']}'", ""
    if client.calls_made >= remaining_budget:
        return [], "company_unverified", "daily MCP call budget exhausted before company could be verified", ""

    profile_result = await client.get_company_profile(company_name=slug)
    about_excerpt = _about_excerpt(profile_result)
    verified, urn = verify_company_and_get_urn(profile_result, job["company"])
    if not verified:
        return [], "company_unverified", f"resolved company page did not match '{job['company']}'", about_excerpt
    if client.calls_made >= remaining_budget:
        return [], "company_unverified", "daily MCP call budget exhausted before employees could be searched", about_excerpt

    employees_result = await client.get_company_employees(company_name=slug)
    people = parse_employees_from_widget(employees_result)
    if people:
        people = await _tag_connections(client, people, urn, remaining_budget)
        return people, "found", "", about_excerpt
    if not urn:
        return [], "no_contacts_found", "no employees found via widget, and no company URN to search further", about_excerpt
    if client.calls_made >= remaining_budget:
        return [], "no_contacts_found", "no employees found via widget; budget exhausted before broader search", about_excerpt

    search_people_result = await client.search_people(keywords="Product Manager", current_company=urn)
    people = parse_people_from_search(search_people_result)
    if people:
        people = await _tag_connections(client, people, urn, remaining_budget)
        return people, "found", "", about_excerpt
    return [], "no_contacts_found", "no matching employees found via widget or people search", about_excerpt


async def run_contact_discovery():
    remaining_budget = preflight()
    config = load_config()
    max_contacts = config["max_contacts_per_company"]
    priority_order = config["contact_priority_order"]
    max_companies = config["max_companies_per_cycle"]

    conn = sqlite3.connect(DB_PATH)
    conn.row_factory = sqlite3.Row
    # Excludes jobs that already have contacts — a job can sit at 'tailored'
    # across multiple runs (e.g. if a later stage failed), and without this
    # exclusion it would get re-processed and its contacts duplicated every
    # time contact discovery runs again.
    jobs = conn.execute(
        """SELECT * FROM jobs WHERE status = 'tailored'
           AND id NOT IN (SELECT DISTINCT job_id FROM contacts)
           ORDER BY relevance_score DESC"""
    ).fetchall()

    calls_made = 0
    errors = None
    processed_companies = 0
    results = []

    try:
        async with LinkedInMCPClient() as client:
            for job in jobs:
                if processed_companies >= max_companies or client.calls_made >= remaining_budget:
                    break
                job = dict(job)

                people, status, reason, _about = await find_company_contacts(client, job, remaining_budget)
                if status == "found" and not rank_contacts(people, priority_order, max_contacts):
                    # Widget/search returned people but none survived ranking
                    # (e.g. none matched any priority category) — still worth
                    # explaining in the digest, distinct from "found".
                    status, reason = "no_contacts_found", "contacts were found but none matched a priority title category"

                finalized = await finalize_contacts(client, people, priority_order, max_contacts, remaining_budget)
                for i, person in enumerate(finalized, start=1):
                    insert_contact(conn, job["id"], person, i)

                conn.execute(
                    "UPDATE jobs SET contact_search_status = ? WHERE id = ?",
                    (status, job["id"]),
                )
                conn.commit()

                processed_companies += 1
                results.append((job["id"], len(finalized), status, reason))
            calls_made = client.calls_made
        clear_backoff()
    except Exception as e:
        errors = str(e)
        trigger_backoff()
    finally:
        log_run(calls_made=calls_made, errors=errors)
        conn.close()

    return results, errors


if __name__ == "__main__":
    with prevent_sleep():
        results, err = asyncio.run(run_contact_discovery())
    if err:
        print(f"Contact discovery ended with error (backoff triggered): {err}")
    else:
        print(f"Contact discovery complete for {len(results)} companies.")
