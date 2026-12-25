"""Move plain credentials of saved tools into sealed storage. --restore puts them back before running older code.

Without --apply this only counts them. Approvals stay valid because the tools themselves do not change.
"""
import argparse
import os

os.environ["DATABASE_AUTO_INIT"] = "false"

from sqlalchemy import create_engine, delete, select, text, update
from sqlalchemy.orm import Session

from app.orm_models import Tool, ToolSecret
from app.tool_secrets import map_credentials, protect, references, reveal


def plain(config) -> int:
    found = []
    map_credentials(config, lambda value: found.append(value) or value)
    return len(found) - sum(value in references(config) for value in found)


def convert(db, *, restore=False, apply=False) -> int:
    changed = 0
    for tool in db.scalars(select(Tool).where(Tool.type.in_(["custom_api", "mcp_streamable_http"])).order_by(Tool.id).with_for_update()):
        config = tool.config or {}
        if not (references(config) if restore else plain(config)):
            continue
        changed += 1
        if not apply:
            continue
        values = {"config": reveal(db, config) if restore else protect(db, tool, config), "updated_at": tool.updated_at}
        db.execute(update(Tool).where(Tool.id == tool.id).values(**values).execution_options(synchronize_session=False))
        if restore:
            db.execute(delete(ToolSecret).where(ToolSecret.tool_id == tool.id))
    return changed


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--apply", action="store_true")
    parser.add_argument("--restore", action="store_true")
    args = parser.parse_args()
    engine = create_engine(os.environ["DATABASE_URL"], hide_parameters=True)
    try:
        with Session(engine) as db, db.begin():
            db.execute(text("SET LOCAL lock_timeout = '5s'"))
            count = convert(db, restore=args.restore, apply=args.apply)
    finally:
        engine.dispose()
    print(f"Tools {'restored' if args.restore else 'sealed'}: {count}." if args.apply else f"Tools to {'restore' if args.restore else 'seal'}: {count}.")


if __name__ == "__main__":
    main()
