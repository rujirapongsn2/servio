"""Print the ConvoHub registry DDL. Pass --apply to install it in the selected PostgreSQL database."""
import argparse
import os

from sqlalchemy import create_engine, inspect, text
from sqlalchemy.dialects import postgresql
from sqlalchemy.schema import CreateIndex, CreateTable

from app.convohub_registry_line import RegistryBase

UPGRADES = (
    "ALTER TABLE convohub_registry_line_messages ADD COLUMN IF NOT EXISTS sender_provider_id VARCHAR(33)",
    "ALTER TABLE convohub_channels ADD COLUMN IF NOT EXISTS deleted_at TIMESTAMP WITHOUT TIME ZONE",
    "ALTER TABLE convohub_registry_line_accounts ALTER COLUMN bot_id DROP NOT NULL",
)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--apply", action="store_true")
    args = parser.parse_args()
    metadata = RegistryBase.metadata
    if not args.apply:
        for table in metadata.sorted_tables:
            print(CreateTable(table, if_not_exists=True).compile(dialect=postgresql.dialect()))
            for index in table.indexes:
                print(CreateIndex(index, if_not_exists=True).compile(dialect=postgresql.dialect()))
        for sql in UPGRADES:
            print(sql + ";")
        return
    database_url = os.environ.get("DATABASE_URL")
    if not database_url:
        raise SystemExit("Set DATABASE_URL to the verified Dev database before using --apply.")
    engine = create_engine(database_url, hide_parameters=True)
    if engine.dialect.name != "postgresql":
        raise SystemExit("Use a PostgreSQL Dev database.")
    try:
        with engine.begin() as connection:
            connection.execute(text("SET LOCAL lock_timeout = '5s'"))
            connection.execute(text("SELECT pg_advisory_xact_lock(2348418741)"))
            metadata.create_all(connection, checkfirst=True)
            for sql in UPGRADES:
                connection.execute(text(sql))
            schema = inspect(connection)
            for table in metadata.sorted_tables:
                actual = {column["name"] for column in schema.get_columns(table.name)}
                if not set(table.columns.keys()) <= actual:
                    raise SystemExit(f"Incompatible table: {table.name}")
    finally:
        engine.dispose()
    print("ConvoHub registry schema is ready.")


if __name__ == "__main__":
    main()
