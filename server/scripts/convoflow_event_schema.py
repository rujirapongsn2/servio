"""PostgreSQL source outbox. Only opted-in channels produce work. No message text copied."""
from sqlalchemy import text

SOURCES = {
    "convohub_registry_line_messages": ("line", "INSERT OR UPDATE OF status"),
    "convohub_whatsapp_messages": ("whatsapp", "INSERT OR UPDATE OF status"),
    "conversation_messages": ("web_chat", "INSERT"),
    "convohub_registry_line_threads": ("takeover", "UPDATE OF operator_id"),
    "convohub_whatsapp_threads": ("takeover", "UPDATE OF operator_id"),
    "convoflow_business_versions": ("approval", "INSERT"),
}

CAPTURE = """
CREATE OR REPLACE FUNCTION convoflow_capture() RETURNS trigger LANGUAGE plpgsql SET search_path FROM CURRENT AS $$
DECLARE
  source_kind text := TG_ARGV[0];
  account integer;
  room_id integer;
  source_key text;
  source_row integer;
  event_kind text := 'message';
  tenant integer;
  moment timestamp := clock_timestamp() AT TIME ZONE 'UTC';
BEGIN
  IF source_kind = 'approval' THEN
    account := CAST(NEW.evidence->'account'->>1 AS integer);
    room_id := CAST(NEW.evidence->>'room' AS integer);
    source_row := CAST(regexp_replace(NEW.evidence->'evidence'->>0, '^.*:', '') AS integer);
    tenant := NEW.workspace_id;
    IF NEW.task = 'order' AND NEW.status = 'confirmed' THEN
      event_kind := 'order_confirmed';
      IF EXISTS (SELECT 1 FROM convoflow_incident_rules r WHERE r.channel_id = account
                 AND r.workspace_id = tenant AND r.enabled
                 AND CAST(NEW.data->>'confirmed_total' AS numeric) >=
                     CAST(r.config->'high'->>(NEW.data->>'currency') AS numeric)) THEN
        event_kind := 'high_order';
      END IF;
    ELSIF NEW.task = 'complaint' THEN event_kind := 'complaint';
    ELSIF NEW.task = 'sentiment' AND NEW.data->>'sentiment' = 'negative' THEN event_kind := 'negative';
    ELSE RETURN NEW;
    END IF;
    source_key := 'approval-' || NEW.record_id || '-' || NEW.version;
  ELSIF source_kind = 'takeover' THEN
    IF NEW.operator_id IS NOT DISTINCT FROM OLD.operator_id THEN RETURN NEW; END IF;
    account := NEW.channel_id;
    room_id := NEW.id;
    source_row := COALESCE(NEW.operator_id,0);
    event_kind := CASE WHEN NEW.operator_id IS NULL THEN 'released' ELSE 'takeover' END;
    source_key := 'mode-' || room_id || '-' || txid_current() || '-' || source_row;
  ELSE
    IF NEW.role NOT IN ('user','assistant') THEN RETURN NEW; END IF;
    source_row := NEW.id;
    source_key := source_kind || '-' || NEW.id;
    IF source_kind = 'web_chat' THEN
      room_id := NEW.conversation_id;
      IF NEW.role='assistant' AND NEW.agent_name='servio:ai_failed' THEN event_kind := 'ai_failed'; END IF;
      SELECT w.channel_id INTO account FROM conversations c
      JOIN servio_workspace_web_sources w ON w.api_key_id=c.api_key_id AND w.team_id=c.team_agent_id
      WHERE c.id=room_id AND c.channel_type='web_widget' AND w.enabled;
    ELSE
      room_id := NEW.thread_id;
      IF source_kind = 'line' THEN
        SELECT channel_id INTO account FROM convohub_registry_line_threads WHERE id=room_id;
      ELSE account := NEW.channel_id;
      END IF;
      source_key := source_key || '-' || NEW.status;
    END IF;
  END IF;
  IF account IS NULL OR room_id IS NULL OR source_row IS NULL THEN RETURN NEW; END IF;
  INSERT INTO convoflow_signals(workspace_id,channel_id,room,key,kind,source_id,at,state)
    SELECT r.workspace_id,account,room_id,source_key,event_kind,source_row,moment,'pending'
    FROM convoflow_incident_rules r JOIN servio_workspace_channels c
      ON c.channel_id=r.channel_id AND c.workspace_id=r.workspace_id
    WHERE r.channel_id=account AND r.enabled AND (tenant IS NULL OR tenant=r.workspace_id)
    ON CONFLICT DO NOTHING;
  RETURN NEW;
END $$"""


def statements():
    yield CAPTURE
    for table, (kind, operations) in SOURCES.items():
        yield f"DROP TRIGGER IF EXISTS convoflow_event ON {table}"
        yield (f"CREATE TRIGGER convoflow_event AFTER {operations} ON {table} "
               f"FOR EACH ROW EXECUTE FUNCTION convoflow_capture('{kind}')")


def install(connection):
    for sql in statements():
        connection.execute(text(sql))
