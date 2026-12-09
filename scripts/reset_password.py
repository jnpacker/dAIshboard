#!/usr/bin/env python3
"""Clear the dashboard's stored password from the command line.

`make reset-password` runs this. It removes the one-way password hash from
the dashboard's SQLite database (`DASH_DB`, default
~/.local/state/llamacpp-dashboard/dashboard.db), so the next visit shows
the first-run setup screen again. A running dashboard keeps its in-memory
copy of the password until it is restarted — restart it after resetting
(`make restart`, or `systemctl --user restart llamacpp-dashboard.service`).

Use it when the password is forgotten or the dashboard is locked out after
five wrong attempts: clearing the hash and restarting returns the page to
first-run setup.

Usage:
    python3 scripts/reset_password.py [--db PATH] [--yes]

`--yes` skips the confirmation prompt (required when stdin is not a
terminal, e.g. scripts and CI).

Exit codes: 0 cleared (or nothing stored), 1 refused or failed.
"""

import argparse
import sys
from pathlib import Path

BASE_DIR = Path(__file__).resolve().parent.parent
if str(BASE_DIR) not in sys.path:
    sys.path.insert(0, str(BASE_DIR))

import store  # noqa: E402  (path set up above)


def main(argv=None) -> int:
    parser = argparse.ArgumentParser(
        prog="reset_password.py",
        description="Clear the dashboard's stored password; the next visit "
        "shows the first-run setup screen again.",
    )
    parser.add_argument(
        "--db",
        default=None,
        help="dashboard database path (default: $DASH_DB or "
        "~/.local/state/llamacpp-dashboard/dashboard.db)",
    )
    parser.add_argument(
        "--yes",
        action="store_true",
        help="clear without asking for confirmation",
    )
    args = parser.parse_args(argv)

    db_path = Path(args.db).expanduser() if args.db else store.default_db_path()
    if not db_path.exists():
        print(f"reset-password: no dashboard database found at {db_path}")
        print("Run the dashboard once first, or point --db at the database in use.")
        return 1

    print(f"dashboard database: {db_path}")
    if not args.yes:
        if not sys.stdin.isatty():
            print("reset-password: pass --yes to clear the password without a prompt.")
            return 1
        answer = input("Clear the stored dashboard password? [y/N] ").strip().lower()
        if answer not in ("y", "yes"):
            print("Cancelled — the stored password is unchanged.")
            return 1

    dashboard = store.DashboardStore(db_path)
    try:
        if dashboard.get_auth_credential() is None:
            print("No password is stored; the dashboard already shows the setup screen.")
            return 0
        if not dashboard.clear_auth_credential():
            print("reset-password: could not update the database.")
            return 1
    finally:
        dashboard.close()

    print("Password cleared. Restart the dashboard to apply it:")
    print("    make restart")
    print("    # or: systemctl --user restart llamacpp-dashboard.service")
    print("The next visit shows the first-run setup screen again.")
    return 0


if __name__ == "__main__":
    sys.exit(main())
