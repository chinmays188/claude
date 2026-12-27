#!/bin/bash
# Runs the job-agent pipeline once per calendar day (IST). Invoked by launchd
# both at the scheduled 7 PM IST time and on every wake/login, so a run
# started late (Mac was asleep at 7 PM) still happens the same day instead
# of being silently skipped.
set -euo pipefail

PROJECT_DIR="/Users/chinmay/claude.md/Project/job-agent"
PYTHON="$PROJECT_DIR/venv/bin/python3"
DB="$PROJECT_DIR/data/job_agent.db"
LOG_DIR="$PROJECT_DIR/logs"
mkdir -p "$LOG_DIR"

export PATH="/Users/chinmay/.local/bin:/opt/homebrew/bin:/usr/local/bin:$PATH"

TODAY_IST=$(TZ=Asia/Kolkata date +%Y%m%d)
LOG_FILE="$LOG_DIR/run_${TODAY_IST}.log"

ALREADY_RAN=$("$PYTHON" - <<PYEOF
import sqlite3
conn = sqlite3.connect("$DB")
row = conn.execute(
    "SELECT 1 FROM stage_runs WHERE run_id LIKE ? LIMIT 1", ("$TODAY_IST%",)
).fetchone()
print("yes" if row else "no")
PYEOF
)

if [ "$ALREADY_RAN" = "yes" ]; then
    echo "$(date): today's run ($TODAY_IST IST) already started — skipping." >> "$LOG_FILE"
    exit 0
fi

# A previous run that crashed or was killed can leave its mcp-server-linkedin
# subprocess alive, holding the LinkedIn browser profile lock and causing
# every subsequent run to fail with "Another LinkedIn MCP client is
# currently using the browser." Since this script only reaches this point
# once per day (the ALREADY_RAN check above short-circuits every other
# launchd trigger), any such process found here is guaranteed stale, not
# a real concurrent run — safe to clear before starting.
STALE_PIDS=$(pgrep -f "mcp-server-linkedin" || true)
if [ -n "$STALE_PIDS" ]; then
    echo "$(date): clearing stale mcp-server-linkedin process(es) from a prior run: $STALE_PIDS" >> "$LOG_FILE"
    kill -9 $STALE_PIDS 2>>"$LOG_FILE" || true
fi

echo "$(date): starting daily run ($TODAY_IST IST)." >> "$LOG_FILE"
cd "$PROJECT_DIR/src"
"$PYTHON" orchestrator.py >> "$LOG_FILE" 2>&1
echo "$(date): run finished with exit code $?." >> "$LOG_FILE"
