import assert from "node:assert/strict";
import { readFileSync } from "node:fs";
import test from "node:test";
import ts from "typescript";

const source = readFileSync(new URL("../src/app/admin/convoflow/model.ts", import.meta.url), "utf8");
const model = {};
new Function("exports", "require", ts.transpileModule(source, { compilerOptions: { module: ts.ModuleKind.CommonJS } }).outputText)(
  model, () => ({ isRow: value => typeof value === "object" && value !== null }),
);

const card = { destination: "CRM", sender: "owner", credential: "token", recipient: "Sales", approved_by: "owner",
  method: "POST", address: "https://crm.invalid/reports", payload: { report: "x" }, review: "abc" };

test("a review without its code or recipient can never lead to a send", () => {
  assert.equal(model.parseDeliveryReview(card).review, "abc");
  assert.equal(model.parseDeliveryReview(card).card.approvedBy, "owner");
  for (const broken of [{ review: "" }, { review: undefined }, { recipient: undefined }, { credential: "live-token" }]) {
    assert.throws(() => model.parseDeliveryReview({ ...card, ...broken }));
  }
  assert.throws(() => model.parseScheduleReview({ actions: [card] }));
  assert.equal(model.parseScheduleReview({ actions: [card, card], review: "all" }).cards.length, 2);
});

test("Workspace templates keep only known report settings", () => {
  const template = { layout: "executive", header: "h", footer: "", logo: true, chart: false };
  assert.deepEqual(model.parseWorkspaceTemplates([{ id: 1, name: "A", template: { ...template, extra: 1 } }]), [{ id: 1, name: "A", template }]);
  assert.throws(() => model.parseWorkspaceTemplates([{ id: 1, name: "A", template: { ...template, layout: "other" } }]));
});
