"""Read-only preflight shared by Docker and native deployments."""
import json
import os

from sqlalchemy import create_engine, inspect


def missing_schema(connection):
    # Load the same model registrations as the installers, including the
    # separate registry and pilot metadata. Importing installers never runs main().
    from app.orm_models import Base
    from app.convohub_line_models import LineBase
    from scripts.install_convohub_registry_schema import RegistryBase
    from scripts.install_convoflow_schema import TABLES

    inspector = inspect(connection)
    tables = set(inspector.get_table_names())
    required = {table.name: table for metadata in (Base.metadata, LineBase.metadata, RegistryBase.metadata)
                for table in metadata.tables.values()}
    required.update((table.name, table) for table in TABLES)
    missing = []
    for name, table in sorted(required.items()):
        if name not in tables:
            missing.append(name)
            continue
        columns = {column["name"]: column for column in inspector.get_columns(name)}
        missing.extend(f"{name}.{column.name}" for column in table.columns if column.name not in columns)
        if name in ("convoflow_workspace_workflows", "convoflow_runs") and not columns.get("channel_id", {}).get("nullable", True):
            missing.append(f"{name}.channel_id (must allow NULL)")
        if name == "convoflow_deliveries" and set(inspector.get_pk_constraint(name)["constrained_columns"]) != {"run_id", "action_id"}:
            missing.append(f"{name}.primary key(run_id, action_id)")
        if name == "convohub_whatsapp_messages":
            if not columns.get("wamid", {}).get("nullable", True):
                missing.append(f"{name}.wamid (must allow NULL)")
            unique = inspector.get_unique_constraints(name)
            if not any(key["column_names"] == ["channel_id", "request_id"] for key in unique):
                missing.append(f"{name}.unique(channel_id, request_id)")
        if name == "convohub_channels":
            checks = inspector.get_check_constraints(name)
            if not any("kind" in c["sqltext"] and "'whatsapp'" in c["sqltext"] for c in checks):
                missing.append(f"{name}.kind (must allow whatsapp)")
    if "convoflow_signals" in tables and connection.dialect.name == "postgresql":
        from scripts.convoflow_event_schema import SOURCES
        installed = set(connection.exec_driver_sql("""
            SELECT relname FROM pg_trigger JOIN pg_class ON tgrelid = pg_class.oid
            WHERE tgname = 'convoflow_event' AND tgenabled IN ('O','A') AND pg_table_is_visible(tgrelid)
        """).scalars())
        missing.extend(f"{name}.convoflow_event" for name in SOURCES if name not in installed)
    return missing


def main():
    # app.database initializes at import unless disabled. Set this before
    # loading any feature models, even when invoked outside the deployer.
    os.environ["DATABASE_AUTO_INIT"] = "false"
    engine = create_engine(os.environ["DATABASE_URL"], connect_args={"connect_timeout": 10})
    try:
        with engine.connect().execution_options(postgresql_readonly=True) as connection:
            connection.exec_driver_sql("SET LOCAL statement_timeout = 15000")
            missing = missing_schema(connection)
    finally:
        engine.dispose()
    if missing:
        print(json.dumps({"missing_schema": missing}))
        raise SystemExit("Schema requires a separately approved migration; deployment stopped")
    print("Read-only schema preflight passed")


if __name__ == "__main__":
    main()
