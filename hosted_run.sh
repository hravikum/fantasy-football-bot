#!/bin/bash
# Runs one job of the bot on GitHub's machines (.github/workflows/bot.yml says when).
#
# GitHub starts every run on a fresh machine, so the files the bot keeps between runs (logs/, and
# the trade watch's memory in cache/) live on the bot-state branch: this brings them back, runs the
# job through run.sh, and saves whatever changed. Until the repository variable BOT_LIVE is "true",
# a run is a shadow: no email goes out and no lineup is changed, so it can run beside the Mac.
#
# Usage: hosted_run.sh [--precheck] <job>     waivers|lineup|gameday|trades|claim
# (--precheck: stdlib-only check for gameday before pip install; writes skip=true|false to GITHUB_OUTPUT)
# (claim: a bid from Slack's Bid button, which the Worker passes in CLAIM_ARGS)
set -uo pipefail
cd "$(dirname "$0")" || exit 1

gameday_is_noop() {
    # Returns 0 (skip) only when kickoffs.json is fresh (<= 24h) and no NFL game kicks off within 95m.
    # Uses Python stdlib only so bot.yml can skip pip install on no-op gameday ticks.
    "${PYTHON:-python}" - "$1" <<'PY'
import json, sys, time
from datetime import datetime, timedelta, timezone

try:
    raw = json.loads(sys.argv[1])
except ValueError:
    sys.exit(1)
if not isinstance(raw, dict) or not isinstance(raw.get("kickoffs"), list):
    sys.exit(1)
fetched_at = raw.get("fetched_at")
if not isinstance(fetched_at, (int, float)) or time.time() - float(fetched_at) > 24 * 3600:
    sys.exit(1)
now = datetime.now(timezone.utc)
window = now + timedelta(minutes=95)
for item in raw["kickoffs"]:
    try:
        kickoff = datetime.fromisoformat(item)
    except (TypeError, ValueError):
        sys.exit(1)
    if kickoff.tzinfo is None:
        kickoff = kickoff.astimezone(timezone.utc)
    else:
        kickoff = kickoff.astimezone(timezone.utc)
    if now < kickoff <= window:
        sys.exit(1)
sys.exit(0)
PY
}

if [ "${1:-}" = "--precheck" ]; then
    SKIP="false"
    if [ "${2:-}" = "gameday" ] && git fetch -q --depth=1 origin bot-state 2>/dev/null; then
        KICKOFFS_JSON="$(git show FETCH_HEAD:cache/kickoffs.json 2>/dev/null || true)"
        if [ -n "$KICKOFFS_JSON" ] && gameday_is_noop "$KICKOFFS_JSON"; then
            SKIP="true"
            echo "No NFL game kicks off within 95 minutes (kickoffs.json is fresh); skipping pip install and run."
        fi
    fi
    if [ -n "${GITHUB_OUTPUT:-}" ]; then
        echo "skip=$SKIP" >>"$GITHUB_OUTPUT"
    fi
    exit 0
fi

# GitHub masks raw secret values, not normalized copies (space-stripped Gmail app passwords or
# braceless/case-folded SWIDs) that Python derives at runtime.
if [ "${GITHUB_ACTIONS:-}" = "true" ]; then
    if [ -n "${GMAIL_APP_PASSWORD:-}" ]; then
        _pw_nospace="${GMAIL_APP_PASSWORD// /}"
        if [ -n "$_pw_nospace" ] && [ "$_pw_nospace" != "$GMAIL_APP_PASSWORD" ]; then
            echo "::add-mask::$_pw_nospace"
        fi
    fi
    if [ -n "${SWID:-}" ]; then
        _swid_bare="$(printf '%s' "$SWID" | tr -d ' \t\r\n{}')"
        if [ -n "$_swid_bare" ]; then
            _swid_upper="$(printf '%s' "$_swid_bare" | tr '[:lower:]' '[:upper:]')"
            _swid_lower="$(printf '%s' "$_swid_bare" | tr '[:upper:]' '[:lower:]')"
            echo "::add-mask::$_swid_bare"
            echo "::add-mask::$_swid_upper"
            echo "::add-mask::$_swid_lower"
            echo "::add-mask::{$_swid_upper}"
            echo "::add-mask::{$_swid_lower}"
        fi
    fi
fi

case "${1:-}" in
    waivers) JOB=(waivers.py --email --rate-shadow) ;;
    lineup)  JOB=(lineup.py) ;;
    gameday) JOB=(lineup.py --near-kickoff) ;;
    trades)  JOB=(trades.py --watch) ;;
    claim)   JOB=(claim.py) ;;
    *) echo "No job for '${1:-}'. Expected one of: waivers, lineup, gameday, trades, claim." >&2; exit 2 ;;
esac
if [ "${BOT_LIVE:-}" = "true" ]; then
    if [ "${JOB[0]}" = "lineup.py" ] || [ "${JOB[0]}" = "claim.py" ]; then JOB+=(--live); fi
else
    export MAIL_TO_LOG=1
    echo "Shadow run: no email goes out and no lineup is changed (repository variable BOT_LIVE is not true)."
fi

# Small files the bot reads back on its next run. players.csv and the snap counts are left out:
# they are public downloads, fetched again in a second or two.
KEPT=(cache/trades_seen.json cache/trades_failed_on.txt cache/kickoffs.json cache/needs_you.json cache/season_over.json)
STATE="${RUNNER_TEMP:-/tmp}/bot-state"
cleanup() {
    git worktree remove --force "$STATE" 2>/dev/null || rm -rf "$STATE"
}
trap cleanup EXIT INT TERM
cleanup

# Distinguish a genuinely missing bot-state branch (ls-remote exit 2) from a transient network/remote
# failure (other non-zero): never silently start an empty orphan branch on a transient error.
BRANCH_STATE="unknown"
for _attempt in 1 2 3; do
    git ls-remote --exit-code --heads origin bot-state >/dev/null 2>&1
    _rc=$?
    if [ "$_rc" -eq 0 ]; then
        BRANCH_STATE="exists"
        break
    elif [ "$_rc" -eq 2 ]; then
        BRANCH_STATE="missing"
        break
    fi
    if [ "$_attempt" -lt 3 ]; then sleep $((_attempt * 2)); fi
done
if [ "$BRANCH_STATE" = "unknown" ]; then
    echo "Could not reach origin to check bot-state; aborting rather than starting with empty state." >&2
    exit 1
elif [ "$BRANCH_STATE" = "exists" ]; then
    _fetched=0
    for _attempt in 1 2 3; do
        if git fetch -q --depth=1 origin bot-state; then
            _fetched=1
            break
        fi
        if [ "$_attempt" -lt 3 ]; then sleep $((_attempt * 2)); fi
    done
    if [ "$_fetched" -ne 1 ]; then
        echo "Could not fetch origin/bot-state; aborting rather than starting with empty state." >&2
        exit 1
    fi
    git worktree add -q --detach "$STATE" FETCH_HEAD
else
    echo "No bot-state branch yet, so this run starts with no logs. seed_state.sh copies the Mac's."
    git worktree add -q --orphan -b bot-state "$STATE"
fi
mkdir -p logs cache
if [ -d "$STATE/logs" ]; then cp -R "$STATE/logs/." logs/; fi
for kept in "${KEPT[@]}"; do
    if [ -f "$STATE/$kept" ]; then cp "$STATE/$kept" "$kept"; fi
done

if [ "${1:-}" = "gameday" ] && [ -f cache/kickoffs.json ] && gameday_is_noop "$(cat cache/kickoffs.json)"; then
    echo "No NFL game kicks off within 95 minutes (kickoffs.json is fresh); skipping season.py and lineup check."
    exit 0
fi

LOG="logs/$(date +%Y-%m).log"
BEFORE=0
if [ -f "$LOG" ]; then BEFORE=$(wc -c <"$LOG"); fi
# After the last week every job has nothing to do. season.py says so in Slack once and exits 3, and
# from then on each run stops here until the timers are paused (timers.py --pause). It runs outside
# run.sh, which would report exit 3 as a failure. A bid from Slack is left to claim.py's own checks.
SEASON=0
if [ "${JOB[0]}" != "claim.py" ]; then
    SAID=$("${PYTHON:-python}" season.py 2>&1)
    SEASON=$?
    if [ -n "$SAID" ]; then
        printf -- '--- %s season.py ---\n%s\nexit %s\n\n' "$(date '+%F %T')" "$SAID" "$SEASON" >>"$LOG"
    fi
fi
if [ "$SEASON" -eq 3 ]; then
    echo "The season is over, so ${JOB[0]} didn't run."
    STATUS=0
else
    PYTHON="${PYTHON:-python}" bash ./run.sh "${JOB[@]}"
    STATUS=$?
fi
# run.sh writes only to the log; this puts the same lines in GitHub's view of the run.
if [ -f "$LOG" ]; then tail -c +"$((BEFORE + 1))" "$LOG"; fi
# mailer.py prints this when a message reached neither Slack nor email. The job has done its work
# and its files are still saved below; failing the run is what gets GitHub to email you.
if [ -f "$LOG" ] && tail -c +"$((BEFORE + 1))" "$LOG" | grep -qF "(nothing delivered:"; then
    echo "A message reached neither Slack nor email (above), so this run is marked failed." >&2
    STATUS=1
fi

sync_state_files() {
    mkdir -p "$STATE/logs" "$STATE/cache"
    cp -R logs/. "$STATE/logs/"
    rm -f "$STATE/logs/claim_probe.log"
    for kept in "${KEPT[@]}"; do
        if [ -f "$kept" ]; then cp "$kept" "$STATE/$kept"; fi
    done
}

sync_state_files
git -C "$STATE" add -A
if ! git -C "$STATE" diff --cached --quiet; then
    COMMIT_MSG="${JOB[*]}, $(date '+%a %b %d %H:%M')"
    git -C "$STATE" -c user.name="fantasy bot" -c user.email="41898282+github-actions[bot]@users.noreply.github.com" \
        commit -qm "$COMMIT_MSG"
    _pushed=0
    for _attempt in 1 2 3; do
        if git -C "$STATE" push -q origin HEAD:refs/heads/bot-state 2>/dev/null; then
            _pushed=1
            break
        fi
        if [ "$_attempt" -lt 3 ]; then
            sleep $((_attempt * 2))
            if git -C "$STATE" fetch -q origin bot-state 2>/dev/null; then
                if ! git -C "$STATE" rebase -q FETCH_HEAD 2>/dev/null; then
                    git -C "$STATE" rebase --abort 2>/dev/null || true
                    git -C "$STATE" checkout -q --detach FETCH_HEAD
                    # Re-apply this run's cache files and append only its new monthly log tail
                    # so neither concurrent run's log output is lost.
                    mkdir -p "$STATE/logs" "$STATE/cache"
                    for kept in "${KEPT[@]}"; do
                        if [ -f "$kept" ]; then cp "$kept" "$STATE/$kept"; fi
                    done
                    for logfile in logs/*; do
                        [ -f "$logfile" ] || continue
                        [ "$logfile" = "logs/claim_probe.log" ] && continue
                        if [ "$logfile" = "$LOG" ]; then
                            tail -c +"$((BEFORE + 1))" "$LOG" >>"$STATE/$LOG"
                        else
                            cp "$logfile" "$STATE/$logfile"
                        fi
                    done
                    git -C "$STATE" add -A
                    if ! git -C "$STATE" diff --cached --quiet; then
                        git -C "$STATE" -c user.name="fantasy bot" \
                            -c user.email="41898282+github-actions[bot]@users.noreply.github.com" \
                            commit -qm "$COMMIT_MSG"
                    fi
                fi
            fi
        fi
    done
    if [ "$_pushed" -ne 1 ]; then
        # The trade watch would forget what it has reported, so this has to reach you.
        echo "Could not save to the bot-state branch: the next run starts from the last save." >&2
        STATUS=1
    fi
fi
exit "$STATUS"
