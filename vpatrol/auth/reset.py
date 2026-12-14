"""Lock-out recovery: remove all users and sessions, so the next start prints a new setup code.

Run on the host that runs the stack (anyone who can do this already controls the system):
    docker compose exec vpatrol python -m vpatrol.auth.reset ./var/patrol.db
then `docker compose restart vpatrol` and read the new setup code in the log. Alerts, rounds and the audit
log are kept; the reset itself is written to the audit log.
"""
from __future__ import annotations

import sys
from pathlib import Path

from vpatrol.store.db import Store


def main(argv: list[str]) -> int:
    if len(argv) != 2 or not Path(argv[1]).exists():
        print("usage: python -m vpatrol.auth.reset <path to patrol.db>")
        return 2
    store = Store(argv[1])
    n = store.remove_all_users()
    store.audit("system", "users_reset", {"removed": n})
    print(f"Removed {n} user(s) and all sessions. Restart the service to get a new setup code.")
    return 0


if __name__ == "__main__":
    raise SystemExit(main(sys.argv))
