"""Print ConvoFlow DDL, or install it in the selected PostgreSQL database with --apply."""
import argparse
import os

from sqlalchemy import create_engine, text
from sqlalchemy.dialects import postgresql
from sqlalchemy.schema import CreateIndex, CreateTable

from scripts import convoflow_event_schema
from app.convoflow_incidents import TABLES as INCIDENT_TABLES
from app.convoflow import Run, StepRun, Workflow, WorkspaceWorkflow
from app.convoflow_orders import Policy, Review, ReviewItem
from app.convoflow_business import BusinessVersion
from app.convoflow_action import WorkspaceDestination, WorkspaceReportGrant
from app.convoflow_artifacts import ArtifactFile, WorkspaceTemplate
from app.orm_models import ToolSecret
from app.convoflow_simulation import Receipt
from app.convoflow_schedule_types import AuditEvent, Delivery, Job, JobPage, Schedule, WorkerPulse

TABLES = [Workflow.__table__, WorkspaceWorkflow.__table__, Run.__table__, StepRun.__table__, Schedule.__table__, Job.__table__,
          JobPage.__table__, Delivery.__table__, Receipt.__table__, ArtifactFile.__table__, WorkspaceDestination.__table__, WorkspaceReportGrant.__table__,
          AuditEvent.__table__, WorkerPulse.__table__, BusinessVersion.__table__, Policy.__table__, Review.__table__, ReviewItem.__table__,
          WorkspaceTemplate.__table__, ToolSecret.__table__] + INCIDENT_TABLES
SCHEDULE_ACTOR_UPGRADE = (
    "ALTER TABLE convoflow_schedules ADD COLUMN IF NOT EXISTS run_as_id INTEGER REFERENCES admins(id) ON DELETE SET NULL"
)


QUEUE_UPGRADES = [
    # P6.3: one receipt per Action. Earlier runs had one Action, named in their saved trace. 2xx only proved acceptance.
    "ALTER TABLE convoflow_deliveries ADD COLUMN IF NOT EXISTS action_id VARCHAR(64) NOT NULL DEFAULT ''",
    "ALTER TABLE convoflow_deliveries ADD COLUMN IF NOT EXISTS attempts INTEGER NOT NULL DEFAULT 1",
    "ALTER TABLE convoflow_deliveries ADD COLUMN IF NOT EXISTS payload_hash VARCHAR(64)",
    """UPDATE convoflow_deliveries d SET action_id = n.node->>'node_id'
       FROM convoflow_runs r CROSS JOIN LATERAL json_array_elements(r.logic) n(node)
       WHERE r.id = d.run_id AND d.action_id = '' AND n.node->>'kind' = 'action'""",
    "UPDATE convoflow_deliveries SET status = 'accepted' WHERE status = 'sent'",
    """DO $$ DECLARE current_key text; BEGIN
         SELECT conname INTO current_key FROM pg_constraint
         WHERE conrelid = 'convoflow_deliveries'::regclass AND contype = 'p' AND array_length(conkey, 1) = 1;
         IF current_key IS NOT NULL THEN
           EXECUTE format('ALTER TABLE convoflow_deliveries DROP CONSTRAINT %I, ADD PRIMARY KEY (run_id, action_id)', current_key);
         END IF;
       END $$""",
    """CREATE INDEX IF NOT EXISTS ix_business_evidence ON convoflow_business_versions
       USING gin ((CAST(evidence->'evidence' AS jsonb)))""",
    """INSERT INTO convoflow_review_items (workspace_id, run_id, node_id, position, proposal)
       SELECT w.workspace_id, r.id, n.node->>'node_id', p.ord - 1, p.item
       FROM convoflow_runs r JOIN convoflow_workspace_workflows w ON w.workflow_id = r.workflow_id
       CROSS JOIN LATERAL json_array_elements(r.logic) n(node)
       CROSS JOIN LATERAL json_array_elements(n.node->'proposals') WITH ORDINALITY p(item, ord)
       WHERE NOT EXISTS (SELECT 1 FROM convoflow_review_items i WHERE i.run_id = r.id)
       ORDER BY r.id, p.ord
       ON CONFLICT (run_id, node_id, position) DO NOTHING""",
    "ALTER TABLE convoflow_schedules ADD COLUMN IF NOT EXISTS interval_minutes INTEGER NOT NULL DEFAULT 60",
    "ALTER TABLE convoflow_schedules ADD COLUMN IF NOT EXISTS cron VARCHAR(100) NOT NULL DEFAULT '0 9 * * *'",
    "ALTER TABLE convoflow_workspace_workflows ALTER COLUMN channel_id DROP NOT NULL",
    "ALTER TABLE convoflow_runs ALTER COLUMN channel_id DROP NOT NULL",
    "ALTER TABLE convoflow_audit_events ADD COLUMN IF NOT EXISTS node_id VARCHAR(64)",
    "ALTER TABLE convoflow_runs ADD COLUMN IF NOT EXISTS actor_id INTEGER",
    "ALTER TABLE convoflow_step_runs ADD COLUMN IF NOT EXISTS actor_id INTEGER",
    "ALTER TABLE convoflow_jobs ADD COLUMN IF NOT EXISTS actor_id INTEGER",
    "ALTER TABLE convoflow_schedules ADD COLUMN IF NOT EXISTS missed_policy VARCHAR(16) NOT NULL DEFAULT 'skip'",
    # P6.4: an approval names its recipient. Older approvals name nobody and must be given again.
    *(f"ALTER TABLE {table} ADD COLUMN IF NOT EXISTS {column}"
      for table in ("convoflow_workspace_destinations", "convoflow_workspace_report_grants")
      for column in ("recipient VARCHAR(80) NOT NULL DEFAULT ''", "approved_by INTEGER", "approved_at TIMESTAMP")),
    # Schedules enabled before reviews existed must be reviewed once before they send again.
    "ALTER TABLE convoflow_schedules ADD COLUMN IF NOT EXISTS reviewed JSON NOT NULL DEFAULT '{}'",
    # P2.5.3: the Source accounts a run or a frozen slot read, and the ones it could not.
    "ALTER TABLE convoflow_runs ADD COLUMN IF NOT EXISTS sources JSON",
    "ALTER TABLE convoflow_jobs ADD COLUMN IF NOT EXISTS sources JSON",
] + [
    "ALTER TABLE convoflow_jobs ADD COLUMN IF NOT EXISTS " + column for column in (
        "claim_token VARCHAR(32)", "heartbeat_at TIMESTAMP", "retry_at TIMESTAMP",
        "failures INTEGER NOT NULL DEFAULT 0", "failure_reason VARCHAR(48)",
        "model_started BOOLEAN NOT NULL DEFAULT false",
        "slot_reason VARCHAR(32)", "merged_into_at TIMESTAMP",
        "last_progress_at TIMESTAMP", "current_node VARCHAR(64)", "processed_count INTEGER NOT NULL DEFAULT 0",
        "reviewed_at TIMESTAMP", "reviewed_by INTEGER", "input_count INTEGER", "next_page INTEGER NOT NULL DEFAULT 0",
    )
]


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--apply", action="store_true")
    args = parser.parse_args()
    schedule_status_upgrade = (
        "ALTER TABLE convoflow_schedules ADD COLUMN IF NOT EXISTS paused_by_edit BOOLEAN NOT NULL DEFAULT false"
    )
    if not args.apply:
        for table in TABLES:
            print(CreateTable(table, if_not_exists=True).compile(dialect=postgresql.dialect()))
            for index in sorted(table.indexes, key=lambda item: item.name):
                print(CreateIndex(index, if_not_exists=True).compile(dialect=postgresql.dialect()))
        print("ALTER TABLE convoflow_runs ADD COLUMN IF NOT EXISTS logic JSON NOT NULL DEFAULT '[]';")
        print(schedule_status_upgrade + ";")
        print(SCHEDULE_ACTOR_UPGRADE + ";")
        for statement in [*QUEUE_UPGRADES, *convoflow_event_schema.statements()]:
            print(statement + ";")
        return

    database_url = os.environ.get("DATABASE_URL")
    if not database_url:
        raise SystemExit("Set DATABASE_URL to the verified Dev database before using --apply.")
    engine = create_engine(database_url, hide_parameters=True)
    try:
        if engine.dialect.name != "postgresql":
            raise SystemExit("ConvoFlow requires PostgreSQL.")
        with engine.begin() as connection:
            connection.execute(text("SET LOCAL lock_timeout = '5s'"))
            connection.execute(text("SELECT pg_advisory_xact_lock(2348418742)"))
            Workflow.metadata.create_all(connection, tables=TABLES)
            # create_all skips tables that already exist, so indexes added later are created here.
            for table in TABLES:
                for index in table.indexes:
                    index.create(connection, checkfirst=True)
            connection.execute(text("ALTER TABLE convoflow_runs ADD COLUMN IF NOT EXISTS logic JSON NOT NULL DEFAULT '[]'"))
            connection.execute(text(schedule_status_upgrade))
            connection.execute(text(SCHEDULE_ACTOR_UPGRADE))
            for statement in QUEUE_UPGRADES:
                connection.execute(text(statement))
            convoflow_event_schema.install(connection)
    finally:
        engine.dispose()
    print("ConvoFlow schema is ready.")


if __name__ == "__main__":
    main()
