import { isRow } from "@/lib/convohub-inbox";
import { workflowFetch } from "@/lib/team-workflow";
import { parseNodeProgress, parseRun, type RunNodeProgress } from "./model";

export async function streamWorkflowRun(workflowId: number, revision: number, onProgress: (node: RunNodeProgress) => Promise<void>) {
  const response = await workflowFetch(`/convoflow/workflows/${workflowId}/runs/stream`, {
    method: "POST", body: JSON.stringify({ revision }),
  });
  if (!response.ok) {
    const error: unknown = await response.json().catch(() => null);
    throw new Error(isRow(error) && typeof error.detail === "string" ? error.detail : "Could not start the workflow.");
  }
  if (!response.body) throw new Error("Workflow updates are unavailable.");
  const reader = response.body.pipeThrough(new TextDecoderStream()).getReader();
  let buffer = "";
  try {
    while (true) {
      const { done, value } = await reader.read();
      if (done) break;
      buffer += value;
      const lines = buffer.split("\n");
      buffer = lines.pop() ?? "";
      for (const line of lines) {
        if (!line.trim()) continue;
        const event: unknown = JSON.parse(line);
        if (!isRow(event)) throw new Error("Invalid workflow update.");
        if (event.type === "node") await onProgress(parseNodeProgress(event));
        else if (event.type === "result") return parseRun(event.run);
        else if (event.type === "error" && typeof event.detail === "string") throw new Error(event.detail);
      }
    }
    throw new Error("The connection ended before the final result. Check Runs before trying again.");
  } finally {
    await reader.cancel().catch(() => {});
  }
}
