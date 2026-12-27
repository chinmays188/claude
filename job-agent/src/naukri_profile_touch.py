import asyncio

from naukri_mcp_client import NaukriMCPClient
from state import preflight, log_run, trigger_backoff, clear_backoff, prevent_sleep

SOURCE = "naukri"


async def run_profile_touch():
    """Re-submits the CURRENT headline unchanged, purely to bump Naukri's
    'recently active' signal for recruiter search ranking. Fetches the
    live headline first (not a static copy from config) so this can never
    drift from — or overwrite — whatever you've actually set on Naukri.

    This is the 'start with a no-op touch' step; real content changes
    (headline/summary rewrites) are a separate, explicitly human-approved
    step to build later, not this script."""
    remaining_budget = preflight(SOURCE)
    calls_made = 0
    errors = None
    result_summary = None

    try:
        async with NaukriMCPClient() as client:
            if client.calls_made >= remaining_budget:
                raise RuntimeError("no naukri call budget remaining today")
            profile = await client.get_profile()
            headline = profile.get("headline") if isinstance(profile, dict) else None
            if not headline:
                result_summary = "no headline found on profile — skipped touch"
            elif client.calls_made >= remaining_budget:
                result_summary = "budget exhausted before touch could be applied"
            else:
                await client.update_headline(headline, confirm=True)
                result_summary = f"touched headline unchanged: {headline!r}"
            calls_made = client.calls_made
        clear_backoff(SOURCE)
    except Exception as e:
        errors = str(e)
        trigger_backoff(SOURCE)
    finally:
        log_run(calls_made=calls_made, errors=errors, source=SOURCE)

    return result_summary, errors


if __name__ == "__main__":
    with prevent_sleep():
        summary, err = asyncio.run(run_profile_touch())
    if err:
        print(f"Profile touch ended with error (backoff triggered): {err}")
    else:
        print(f"Profile touch complete: {summary}")
