"""Print the ConvoHub registry DDL. Pass --apply to install it in the selected PostgreSQL database."""
import argparse
import os

from sqlalchemy import create_engine, inspect, text
from sqlalchemy.dialects import postgresql
from sqlalchemy.schema import CreateIndex, CreateTable

from app.convohub_whatsapp_send import WhatsAppTemplate  # noqa: F401  registers the template table
from app.convohub_whatsapp_inbox import WhatsAppAgent, WhatsAppRead  # noqa: F401  registers inbox tables
from app.omnichannel_consent import ContactConsent  # noqa: F401  registers the consent table
from app.omnichannel_ledger import RegistryBase

UPGRADES = (
    "ALTER TABLE convohub_registry_line_messages ADD COLUMN IF NOT EXISTS sender_provider_id VARCHAR(33)",
    "ALTER TABLE convohub_channels ADD COLUMN IF NOT EXISTS deleted_at TIMESTAMP WITHOUT TIME ZONE",
    "ALTER TABLE convohub_registry_line_accounts ALTER COLUMN bot_id DROP NOT NULL",
    # P2.2: replace the unnamed kind check (named by PostgreSQL) with a named one that allows WhatsApp.
    """DO $$ DECLARE name text; BEGIN
      FOR name IN SELECT conname FROM pg_constraint WHERE conrelid = 'convohub_channels'::regclass AND contype = 'c'
          AND pg_get_constraintdef(oid) LIKE '%facebook%' AND conname <> 'ck_convohub_channels_kind' LOOP
        EXECUTE format('ALTER TABLE convohub_channels DROP CONSTRAINT %I', name);
      END LOOP;
      IF NOT EXISTS (SELECT 1 FROM pg_constraint WHERE conname = 'ck_convohub_channels_kind') THEN
        ALTER TABLE convohub_channels ADD CONSTRAINT ck_convohub_channels_kind
          CHECK (kind IN ('team_agent', 'line', 'facebook', 'whatsapp'));
      END IF;
    END $$""",
    # P2.3.2: outbound rows are reserved before Meta returns a wamid, and are deduplicated by request_id.
    "ALTER TABLE convohub_whatsapp_messages ALTER COLUMN wamid DROP NOT NULL",
    "ALTER TABLE convohub_whatsapp_messages ADD COLUMN IF NOT EXISTS request_id VARCHAR(36)",
    "ALTER TABLE convohub_whatsapp_messages ADD COLUMN IF NOT EXISTS sender_id INTEGER",
    """DO $$ BEGIN
      IF NOT EXISTS (SELECT 1 FROM pg_constraint WHERE conname = 'uq_convohub_whatsapp_messages_request') THEN
        ALTER TABLE convohub_whatsapp_messages ADD CONSTRAINT uq_convohub_whatsapp_messages_request
          UNIQUE (channel_id, request_id);
      END IF;
    END $$""",
    # P2.4.1: the operator who took a WhatsApp conversation over.
    "ALTER TABLE convohub_whatsapp_threads ADD COLUMN IF NOT EXISTS operator_id INTEGER REFERENCES admins(id) ON DELETE SET NULL",
    # P2.4.2: per-room response mode and state generation for WhatsApp AI replies.
    "ALTER TABLE convohub_whatsapp_threads ADD COLUMN IF NOT EXISTS mode VARCHAR(6)",
    "ALTER TABLE convohub_whatsapp_threads ADD COLUMN IF NOT EXISTS generation VARCHAR(36)",
    # Rooms taken over before modes existed stay with people, even if the holder later loses access.
    "UPDATE convohub_whatsapp_threads SET mode = 'MANUAL' WHERE operator_id IS NOT NULL AND mode IS NULL",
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
