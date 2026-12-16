"""
CLI entry point for the LoseIt sync.

  python scraper.py login   -> prompts for email/password, logs in through
                               the app's token API (auth.py) and saves tokens
  python scraper.py run     -> syncs from the app API (loseit_api.py) and
                               stores days through yesterday (or from
                               --since YYYY-MM-DD)

The file keeps its old name because launchd and run-scraper.sh call it; the
Playwright scraper of loseit.com it used to hold was removed when LoseIt
closed its web app on 2026-12-16.
"""
import argparse
import getpass
from datetime import date, timedelta

import auth
import db


def do_login():
    """Prompt for LoseIt credentials and log in through the app's token API."""
    default = (auth.load_tokens() or {}).get("username", "")
    prompt = f"LoseIt email [{default}]: " if default else "LoseIt email: "
    username = input(prompt).strip() or default
    if not username:
        raise SystemExit("An email address is required.")
    password = getpass.getpass("LoseIt password (not shown): ")
    try:
        auth.password_login(username, password)
    except auth.AuthError as exc:
        raise SystemExit(str(exc))
    print(f"Logged in. Tokens saved to {auth.TOKENS_PATH}.")


def resolve_since(since: str | None, today: date | None = None) -> date:
    """Start date for a run: explicit --since, else last stored daily_summary
    date (re-fetched in case it was edited), else 7 days before today.

    A default run therefore catch-up-fills any gap from the last valid
    fetch through yesterday, including after a stretch of failed jobs.
    """
    today = today or date.today()
    if since:
        return date.fromisoformat(since)
    last = db.latest_date("daily_summary")
    return date.fromisoformat(last) if last else (today - timedelta(days=7))


if __name__ == "__main__":
    parser = argparse.ArgumentParser()
    sub = parser.add_subparsers(dest="cmd", required=True)
    sub.add_parser("login")
    run_p = sub.add_parser("run")
    run_p.add_argument("--since", type=str, default=None, help="YYYY-MM-DD, defaults to the last recorded date (re-fetched in case it was edited) through yesterday")
    args = parser.parse_args()

    if args.cmd == "login":
        do_login()
    elif args.cmd == "run":
        import loseit_api

        db.init_db()
        loseit_api.run(resolve_since(args.since))
