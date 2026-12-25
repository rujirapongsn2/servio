"""Exercise both release entry points in a new schema of the disposable test DB."""
import json
import os
from pathlib import Path
import subprocess
import sys
from uuid import uuid4

import pytest
from sqlalchemy import create_engine, inspect
from sqlalchemy.schema import CreateSchema, DropSchema

ROOT = Path(__file__).resolve().parents[2]
URL = os.getenv("CONVOHUB_TEST_DATABASE_URL")


@pytest.mark.skipif(not URL, reason="requires an isolated PostgreSQL test database")
def test_core_upgrade_preflight_and_repeat_install():
    schema = "release_" + uuid4().hex
    engine = create_engine(URL)
    env = dict(os.environ, DATABASE_URL=URL, DATABASE_AUTO_INIT="false",
               PGOPTIONS=f"-c search_path={schema}", PYTHONPATH=str(ROOT / "server"))

    def run(*args, auto="false"):
        return subprocess.run([sys.executable, *args], cwd=ROOT / "server",
                              env={**env, "DATABASE_AUTO_INIT": auto},
                              capture_output=True, text=True, timeout=60)

    with engine.begin() as conn:
        conn.execute(CreateSchema(schema))
    try:
        # Only the original Core models are loaded in this process.
        core = run("-c", "from app.orm_models import Base; from app.db_config import engine; "
                         "Base.metadata.create_all(engine)")
        assert core.returncode == 0, core.stderr
        before = inspect(engine).get_table_names(schema=schema)
        assert "admins" in before and "convoflow_jobs" not in before
        check = run("-m", "app.schema_preflight", auto="true")
        assert check.returncode == 1, check.stdout
        missing = json.loads(check.stdout)["missing_schema"]
        assert {"convoflow_review_items", "convoflow_order_policies", "convoflow_proposal_reviews", "convoflow_business_versions", "convoflow_jobs", "convohub_line_entries", "convohub_whatsapp_messages",
                "servio_conversation_events", "servio_contact_consent", "servio_workspace_whatsapp_agents"} <= set(missing)
        assert inspect(engine).get_table_names(schema=schema) == before
        for attempt in range(2):
            for module in ("convohub_line", "convohub_registry", "convoflow"):
                install = run("-m", f"scripts.install_{module}_schema", "--apply")
                assert install.returncode == 0, install.stderr
            check = run(str(ROOT / "scripts/deploy/schema_check.py"))
            assert check.returncode == 0, (check.stdout, check.stderr)
            if not attempt:
                with engine.begin() as conn:
                    conn.exec_driver_sql(f'ALTER TABLE "{schema}".convoflow_schedules DROP COLUMN cron, DROP COLUMN interval_minutes')
                    conn.exec_driver_sql(f'ALTER TABLE "{schema}".convoflow_jobs DROP COLUMN sources')
                    conn.exec_driver_sql(f'ALTER TABLE "{schema}".convoflow_runs ALTER COLUMN channel_id SET NOT NULL')
                    conn.exec_driver_sql(f'ALTER TABLE "{schema}".convohub_whatsapp_messages '
                                         'DROP CONSTRAINT uq_convohub_whatsapp_messages_request')
                check = run("-m", "app.schema_preflight")
                assert check.returncode == 1
                assert set(json.loads(check.stdout)["missing_schema"]) == {
                    "convoflow_schedules.cron", "convoflow_schedules.interval_minutes",
                    "convoflow_jobs.sources", "convoflow_runs.channel_id (must allow NULL)",
                    "convohub_whatsapp_messages.unique(channel_id, request_id)",
                }
    finally:
        with engine.begin() as conn:
            conn.execute(DropSchema(schema, cascade=True))
        engine.dispose()
