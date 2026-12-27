"""Stable dedup key for Naukri job postings.

Naukri's search results don't include a usable jobId field (observed null
on every result during the trial), but the job's URL path is stable across
repeated searches and different keyword searches for the same posting --
verified empirically on 2026-12-27. The only variance seen was in query-
string tracking params (e.g. ?src=directSearch&sid=...&xp=1&px=1), which
carry no identifying information and must be stripped before comparison.
"""


def naukri_job_key(url: str) -> str:
    """Returns a stable dedup key for a Naukri job URL: the path only,
    with any query string removed. Use this (not the raw url) as the
    unique key when checking whether a job has already been seen."""
    if not url:
        raise ValueError("naukri_job_key: empty url")
    return url.split("?", 1)[0].rstrip("/")
