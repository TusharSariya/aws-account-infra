"""Record who may own MEGA for one hosted Gemini environment.

`on` lets portable Studio claim MEGA after the legacy sync worker has stopped. `off` returns it
before a rollback restarts legacy. The Studio runtime login cannot change this flag. This tool
cannot see the cluster: the operator confirms that the other worker is stopped. See README.md.
"""

import json
import os
import sys

import psycopg

from bootstrap import ORG, PROJECTS, api, check_project, connect
from gemini_schema import MIGRATION_LOCK, Refused, read_ledger, roles_of

CONFIRMATIONS = {"on": "legacy sync is stopped", "off": "portable sync is stopped"}


def run(direction, environment, *, password, confirmation, open_connection=connect, report=print):
    if direction not in CONFIRMATIONS or environment not in PROJECTS:
        raise Refused("Unknown handoff or environment")
    if confirmation != CONFIRMATIONS[direction]:
        raise Refused(f"This handoff requires the confirmation '{CONFIRMATIONS[direction]}'")
    project, wanted = PROJECTS[environment], direction == "on"
    with open_connection(project, roles_of(project)["owner"].role, password) as db:
        if not read_ledger(db, environment, project):
            raise Refused("No Studio migrations are recorded for this target")
        with db.transaction():
            db.execute("SET LOCAL lock_timeout = '5s'")
            db.execute("SET LOCAL statement_timeout = '30s'")
            db.execute("SELECT pg_advisory_xact_lock(%s)", (MIGRATION_LOCK,))
            rows = db.execute(
                "SELECT handoff_initialized, owner_token IS NULL FROM gemini.mega_ownership WHERE singleton FOR UPDATE"
            ).fetchall()
            if len(rows) != 1 or not rows[0][1]:
                raise Refused("A sync worker still holds the MEGA ownership marker")
            if wanted and db.execute(
                "SELECT count(*) FROM gemini.catalog_receipts WHERE operation='migration.baseline'"
            ).fetchone() != (1,):
                raise Refused("The catalog has not been published")
            changed = db.execute(
                """UPDATE gemini.mega_ownership SET handoff_initialized=%s
                   WHERE singleton AND owner_token IS NULL AND handoff_initialized <> %s""",
                (wanted, wanted),
            ).rowcount
            if changed != int(rows[0][0] != wanted):
                raise Refused("The handoff flag did not change exactly once")
    report(json.dumps({"environment": environment, "handoff_initialized": wanted, "changed": bool(changed)}))


def main(direction):
    environment = os.environ["TARGET_ENVIRONMENT"]
    if environment not in PROJECTS:
        raise Refused("Unknown environment")
    if api("organizations/" + ORG)["plan"] != "free":
        raise Refused("Expected the approved free organization")
    check_project(PROJECTS[environment])
    run(
        direction, environment,
        password=os.environ[roles_of(PROJECTS[environment])["owner"].password_key],
        confirmation=os.environ.get("HANDOFF_CONFIRMATION", ""),
    )


if __name__ == "__main__":
    if os.environ.get("GITHUB_REF") != "refs/heads/main" or os.environ.get("GITHUB_ACTIONS") != "true":
        raise SystemExit("Use the protected main workflow")
    try:
        main(sys.argv[1])
    except psycopg.Error as error:
        raise SystemExit(f"Database check failed: {type(error).__name__} {error.sqlstate}") from None
    except KeyError as error:
        raise SystemExit(f"Refused: missing protected input {error.args[0]}") from None
    except RuntimeError as error:
        raise SystemExit(f"Refused: {error}") from None
