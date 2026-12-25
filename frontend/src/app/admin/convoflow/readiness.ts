import { isAlert, nodeOutputs, reportFormats, selectionReady, upstreamBranchNodes, type Definition, type StepKind } from "./model";

type Issue = {
  code: "merge_inputs" | "missing" | "connect" | "channel" | "selection" | "rule" | "integration" | "message" | "attachment" | "formats" | "keywords" | "choice_names" | "choice_thresholds" | "condition_keyword" | "condition_branch";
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
      case "merge": if (definition.edges.filter(edge => edge.target === node.id).length < 2) issues.push({...issue,code:"merge_inputs"}); break;
      case "source":
        if (node.channel_id === null && !node.selection) issues.push({ ...issue, code: "channel" });
        else if (node.selection && !selectionReady(node.selection)) issues.push({ ...issue, code: "selection" });
        break;
      case "semantic": if (!node.rule.trim()) issues.push({ ...issue, code: "rule" }); break;
      case "condition": {
        if (!node.conditions) break;
        const sources = upstreamBranchNodes(definition, node.id);
        if (node.conditions.rules.some(rule => rule.kind === "keyword" && !rule.term.trim())) {
          issues.push({ ...issue, code: "condition_keyword" });
        }
        if (node.conditions.rules.some(rule => {
          if (rule.kind !== "branch") return false;
          const source = sources.find(source => source.id === rule.node_id);
          return !source || !rule.branch || !nodeOutputs(source)?.includes(rule.branch);
        })) issues.push({ ...issue, code: "condition_branch" });
        break;
      }
      case "choice": {
        if (!node.decision) break;
        const labels = node.decision.options.map(option => option.label.trim().toLowerCase());
        if (labels.some(label => !label) || new Set(labels).size !== labels.length) {
          issues.push({ ...issue, code: "choice_names" });
        }
        if ([node.decision.min_confidence, node.decision.min_probability, node.decision.min_margin]
          .some(value => value !== null && (!Number.isFinite(value) || value < 0 || value > 1))) {
          issues.push({ ...issue, code: "choice_thresholds" });
        }
        break;
      }
      case "action": if (!node.simulation?.length && (!node.integration_id || !node.integration_version)) issues.push({ ...issue, code: "integration" });
        else if (isAlert(definition, node.id) && !node.message?.trim()) issues.push({ ...issue, code: "message" });
        else if (node.attachment && !reportFormats(definition, node.id).includes(node.attachment)) issues.push({ ...issue, code: "attachment" });
        break;
      case "artifacts": if (!node.formats.length) issues.push({ ...issue, code: "formats" }); break;
      case "keyword": if (node.words.length > 10 || node.words.some(word => word.length > 100)) issues.push({ ...issue, code: "keywords" }); break;
    }
  }
  return issues;
}
