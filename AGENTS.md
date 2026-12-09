# LoseIt Local MCP: agent instructions

Shared rules (pull before work, tests and lint, secrets, commit attribution)
live in the global `~/.config/agents/AGENTS.md`. If that file is not loaded
(cloud or CI sessions), the short version is: `git pull --ff-only` first, run
the tests below before committing, never commit secrets, and end agent commits
with a `Co-Authored-By: <Tool> (<model>) <email>` trailer.

## Which coding agent

Use Claude Code with Sonnet for small, contained fixes driven by an alert email
(scrape timeouts, expired sessions, catch-up runs). Use Opus 5.5 for multi-file,
schema, or session-security changes. Grok Build is the second opinion.

## Repo specifics

- After a pull that touches `requirements.txt`:
  `source .venv/bin/activate && pip install -r requirements.txt`, and if
  Playwright changed, `python -m playwright install chromium`.
- Tests: `.venv/bin/python -m pytest` (CI runs the same suite).

## Context

I use LoseIt for diet/calorie tracking. There's no official API. This
project reads my own account through the iOS app's sync API, stores it
locally, and exposes it to Claude Desktop via MCP — mirroring an existing
Garmin MCP setup (local Python fetcher → SQLite → stdio MCP server →
`claude_desktop_config.json`). LoseIt closes the web app on 2026-12-16, so
the Playwright scraper of loseit.com (`run --browser`) no longer works after
that date.

**Known constraint:** the sync format is undocumented protobuf, mapped from
a traffic capture. Flag clearly if something makes unattended daily runs
non-viable (e.g. LoseIt requires solving a CAPTCHA on every login).

## Layout

- `src/db.py` — SQLite schema + helpers (`daily_summary`, `food_log`,
  `weight_log`, `water_log`).
- `src/loseit_mcp.py` — MCP server (mcp v2) exposing 4 read-only tools:
  `get_daily_summary`, `get_food_log`, `get_weight_history`,
  `get_water_log`.
- `src/auth.py` — login and token refresh through the iOS app's OAuth
  endpoint (`sync.loseit.com/account/login`, found by capturing the app's
  traffic). Tokens in `~/.loseit-data/tokens.json`; the access token doubles
  as the web `fn_auth`/`liauth` cookies.
- `src/loseit_api.py` — the daily fetch. Pulls changed records from
  `gateway.loseit.com/user/loseItTransactionBundle` (protobuf), mirrors them
  in `api_record`, keeps sync state in `api_sync` (`since_ms`,
  `complete_from`, `water_goal`), and rebuilds days into the four tables.
  Field numbers are documented at the top of the module.
- `src/scraper.py` — CLI entry point. `login` prompts for email/password
  and logs in via `auth.py` (`--browser` for the old headed-browser login);
  `run` syncs from the API through yesterday (or `--since YYYY-MM-DD`).
  `run --browser [--headed]` is the old Playwright scraper of loseit.com,
  dead after 2026-12-16. Individual exercise entries are deliberately not
  stored; only the day's exercise-calorie total is kept.
- `src/daily_email.py` — renders one stored day as the bot-parsable
  `loseit-daily/1` email body; `run-scraper.sh` sends it to
  `LOSEIT_DAILY_SUMMARY_EMAIL` after a successful run. Changing the format
  breaks downstream parsers: bump the `format:` version.
- `scripts/install-launchd.sh` — writes launchd agents into
  `~/Library/LaunchAgents` with absolute paths derived at install time
  (labels: `com.loseit-mcp.scraper`, `com.loseit-mcp.scraper-health`).
  `--email` / `--summary-email` put the addresses in the plist env only;
  never commit a real address.
- `requirements.txt` — playwright, mcp, httpx (token API).

## Changing the API sync

When LoseIt changes the sync format, recapture the app's traffic rather than
guessing: install the LoseIt iPhone app on the Mini (Apple Silicon runs it),
run `mitmdump --allow-hosts 'loseit\.com' -w loseit.flow` with the
Ethernet HTTP/HTTPS proxy pointed at it and its CA trusted in the login
keychain, then use the app. Turn the proxy off and delete the CA afterwards.
Don't call the token refresh in a loop: LoseIt answers HTTP 429 after a
handful of refreshes.

Check a change against stored days (back up `loseit.db` first):

```
.venv/bin/python src/scraper.py run --since <date>
sqlite3 ~/.loseit-data/loseit.db "SELECT * FROM daily_summary ORDER BY date DESC LIMIT 5;"
sqlite3 ~/.loseit-data/loseit.db "SELECT * FROM food_log ORDER BY date DESC LIMIT 10;"
```

A change is done when 2-3 real days match the LoseIt app by hand and a
`run` succeeds (that is how it runs daily). Logs: `~/.loseit-data/logs/`.

The MCP server is wired into Claude Desktop through
`~/Library/Application Support/Claude/claude_desktop_config.json`, which
also holds other `mcpServers` entries (`garmin`): merge, don't overwrite.

## Guardrails

- Don't guess at LoseIt's sync fields — map them from a real capture and
  check them against stored days.
- Don't weaken session security (e.g. don't print or log my LoseIt
  password or tokens; `.env`/`state.json`/`tokens.json` should stay out of any git commit —
  confirm `.gitignore` covers them if I decide to put this in git).
- If LoseIt's login flow requires solving anything that can't run
  unattended (recurring CAPTCHA, email verification each time), stop and
  tell me — that changes whether the daily scheduled run is viable at all,
  and I'd rather know than have it silently fail every morning.
- Cross-check synced numbers against the LoseIt app before calling any step
  done — don't assume a field mapping is right because the run didn't throw.
