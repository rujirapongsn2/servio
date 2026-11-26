import type { Definition, StepKind } from "./model";

type Issue = {
  code: "missing" | "connect" | "channel" | "rule" | "integration" | "formats" | "keywords";
  kind: StepKind;
  nodeId?: string;
  from?: StepKind;
};

export function workflowIssues(definition: Definition): Issue[] {
  const byKind = new Map(definition.nodes.map(node => [node.kind, node]));
  const required: StepKind[] = ["manual", "source", "window"];
  if (byKind.has("keyword")) required.push("keyword");
  const issues: Issue[] = [];
  for (const [index, kind] of required.entries()) {
    const node = byKind.get(kind);
    if (!node) {
      issues.push({ code: "missing", kind });
      continue;
    }
    if (index > 0) {
      const from = required[index - 1];
      const parent = byKind.get(from);
      if (parent && !definition.edges.some(edge => edge.source === parent.id && edge.target === node.id && edge.branch === null)) {
        issues.push({ code: "connect", kind, nodeId: node.id, from });
      }
    }
  }

  const reachable = new Set<string>();
  const trigger = byKind.get("manual");
  if (trigger) reachable.add(trigger.id);
  for (let i = 0; i < definition.nodes.length; i++) {
    for (const edge of definition.edges) {
      if (reachable.has(edge.source)) reachable.add(edge.target);
    }
  }
  for (const node of definition.nodes) {
    const issue = { kind: node.kind, nodeId: node.id };
    if (!required.includes(node.kind) && !reachable.has(node.id)) {
      issues.push({ ...issue, code: "connect", from: node.kind === "action" || node.kind === "artifacts" ? "summary" : undefined });
    }
    switch (node.kind) {
      case "source": if (node.channel_id === null) issues.push({ ...issue, code: "channel" }); break;
      case "semantic": if (!node.rule.trim()) issues.push({ ...issue, code: "rule" }); break;
      case "action": if (!node.integration_id || !node.integration_version) issues.push({ ...issue, code: "integration" }); break;
      case "artifacts": if (!node.formats.length) issues.push({ ...issue, code: "formats" }); break;
      case "keyword": if (node.words.length > 10 || node.words.some(word => word.length > 100)) issues.push({ ...issue, code: "keywords" }); break;
    }
  }
  return issues;
}
