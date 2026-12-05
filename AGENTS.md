# AGENTS.md — Guardrails for AI Coding Sessions

## Branch & Git Hygiene
- **Never commit or push directly to `main` or `bot-state`.** `cron-job.org` and the Cloudflare Worker dispatch `bot.yml` directly against `ref: "main"`, and `bot-state` holds live runtime state/logs.
- Always work on an isolated feature/audit branch (e.g., `audit/pass1`, `fix/...`), run all offline tests, and show `git diff --stat` before committing or pushing.
- **Keep this repository Private.** `origin/bot-state` and GitHub Actions logs contain real league names, manager activity, and strategy outputs.

## Offline Verification Commands
Run all three checks after edits (zero secrets, zero live network calls):
```bash
bash -n hosted_run.sh run.sh seed_state.sh install_schedule.sh
for f in test_*.py; do .venv/bin/python3 "$f" || exit 1; done
node slack-worker/worker.test.js
```
- **Unit tests vs. backtests:** `test_*.py` and `slack-worker/worker.test.js` are fast offline unit tests (also enforced by `.github/workflows/ci.yml` on `push`/`pull_request`). By contrast, `lineup_test.py`, `rate_test.py`, `snap_test.py`, and `value_test.py` are historical replay/backtest scripts—do not confuse them with the unit suite.

## Secrets & Live-Write Guardrails
- **Never read, print, or echo `.env`** or raw credentials (`ESPN_S2`, `SWID`, `ANTHROPIC_API_KEY`, `GMAIL_APP_PASSWORD`, `SLACK_BOT_TOKEN`, `CRONJOB_API_KEY`, `GITHUB_DISPATCH_TOKEN`). Keep local `.env` at mode `0600`.
- **Never run live-write or outbound-notification commands without explicit user confirmation:**
  - `lineup.py --live` (writes ESPN roster slots)
  - `claim.py --live` or `claim_probe.py --send/--change/--cancel` (places/modifies/cancels ESPN waiver claims)
  - `waivers.py --email`, `trades.py --watch`, `shadow.py --email`, `slack_preview.py --post` (posts to Slack/Gmail)
  - `timers.py` without `--dry-run`, or `timers.py --pause/--resume` (mutates `cron-job.org`)
  - `seed_state.sh` (pushes `bot-state`)
- On GitHub Actions, live writes are gated by repository variable `BOT_LIVE == "true"`; shadow runs omit `--live` and set `MAIL_TO_LOG=1` (except `claim.py`, which posts a buttonless shadow reply in Slack so the user isn't left waiting).
- Scripts exit `2` when they have already delivered their own `mailer.alert()` (otherwise `1`); `run.sh` skips its fallback alert on exit `2` while still exiting non-zero.

## Operational Notes
- **Cloudflare Worker deployment is manual:** Changes to `slack-worker/worker.js` do not auto-deploy on merge; paste the updated file and click **Deploy** in the Cloudflare Workers dashboard.
- **Timer updates:** Changes to `timers.py` require running `.venv/bin/python3 timers.py --dry-run` then `.venv/bin/python3 timers.py` locally.
- **Module naming:** `slack.py` at repo root would shadow a third-party `slack` package if ever added—keep dependencies minimal and pinned in `requirements.txt`.
- **Timezones:** Store and compare ESPN timestamps in timezone-aware UTC (`espn.from_ms`/`espn.as_utc`); convert to `America/New_York` (`espn.to_eastern`) for display only.
