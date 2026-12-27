"""Runs LLM prompts through the logged-in Claude Code CLI subscription
session instead of a metered Anthropic API key, so scoring/tailoring/
outreach stages cost nothing beyond the existing Claude subscription and
can still run unattended under launchd."""
import subprocess

CLAUDE_BIN = "claude"
DEFAULT_TIMEOUT = 180


def complete(prompt, timeout=DEFAULT_TIMEOUT):
    try:
        result = subprocess.run(
            [CLAUDE_BIN, "-p", prompt, "--output-format", "text"],
            capture_output=True, text=True, timeout=timeout,
        )
    except FileNotFoundError:
        raise RuntimeError("claude CLI not found on PATH — is Claude Code installed and logged in?")
    except subprocess.TimeoutExpired:
        raise RuntimeError(f"claude CLI call timed out after {timeout}s")
    if result.returncode != 0:
        raise RuntimeError(f"claude CLI exited {result.returncode}: {result.stderr.strip()[:500]}")
    return result.stdout.strip()
