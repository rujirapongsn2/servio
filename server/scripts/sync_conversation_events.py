"""Reconcile the omnichannel event ledger with legacy LINE and Web Chat records (PRD P2.1).

Without --apply the ledger is only compared, never written. With --apply it is synced first, then compared.
Exit status 1 means at least one channel does not match, so no reader may switch to the ledger yet.
"""
import argparse
import json
import os
import sys

from sqlalchemy import create_engine, text
from sqlalchemy.orm import Session

from app import omnichannel_ledger as ledger


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--apply", action="store_true", help="sync the ledger before reconciling")
    parser.add_argument("--workspace", type=int, help="limit to one Workspace ID")
    args = parser.parse_args()
    database_url = os.environ.get("DATABASE_URL")
    if not database_url:
        raise SystemExit("Set DATABASE_URL to the verified database first.")
    engine = create_engine(database_url, hide_parameters=True)
    if engine.dialect.name != "postgresql":
        raise SystemExit("Use a PostgreSQL database.")
    report = {}
    try:
        with Session(engine) as db, db.begin():
            db.execute(text("SET LOCAL lock_timeout = '5s'"))
            db.execute(text("SELECT pg_advisory_xact_lock(2348418742)"))
            if args.apply:
                report["sync"] = ledger.sync(db, args.workspace)
            report["reconcile"] = ledger.reconcile(db, args.workspace)
    finally:
        engine.dispose()
    print(json.dumps(report, indent=2, ensure_ascii=False))
    sys.exit(0 if report["reconcile"]["match"] else 1)


if __name__ == "__main__":
    main()
