import assert from "node:assert/strict";
import { readFileSync } from "node:fs";
import test from "node:test";
import ts from "typescript";

function load(path, require) {
  const source = readFileSync(new URL(path, import.meta.url), "utf8");
  const exported = {};
  const { outputText } = ts.transpileModule(source, { compilerOptions: { module: ts.ModuleKind.CommonJS, target: ts.ScriptTarget.ES2020 } });
  new Function("exports", "require", outputText)(exported, require);
  return exported;
}

const model = load("../src/app/admin/convoflow/model.ts", () => ({ isRow: value => typeof value === "object" && value !== null }));
const { workflowIssues } = load("../src/app/admin/convoflow/readiness.ts", () => model);

const options = {
  accounts: [{ id: 11, type: "line", name: "OA", groupId: null }, { id: 12, type: "whatsapp", name: "WA 1", groupId: 5 }],
  groups: [{ id: 5, name: "Sales WABA" }],
};
const previewBody = (overrides = {}) => ({
  workspace_id: 1, membership: "static", pinned: [11, 12], complete: true,
  accounts: [
    { channel_id: 11, channel_type: "line", name: "OA", messages: 4, rooms: 2, selected_rooms: null },
    { channel_id: 12, channel_type: "whatsapp", name: "WA 1", messages: 1, rooms: 1, selected_rooms: [{ id: 3, name: null }] },
  ],
  excluded: [],
  totals: { accounts: 2, rooms: 3, messages: 5 },
  ...overrides,
});

test("every selection the picker builds is one the server contract accepts", () => {
  const pinned = { kind: "workspace", membership: "include_new", pinned: null };
  const built = [
    model.selectionOfKind("workspace", null, options),
    model.toggleChannelType(model.selectionOfKind("channel_types", pinned, options), "whatsapp"),
    model.selectionOfKind("account_group", pinned, options),
    model.toggleAccount(model.selectionOfKind("accounts", null, options), 12),
    model.toggleRoom(model.selectionOfKind("rooms", null, options), 11, 7),
  ];
  for (const selection of built) {
    assert.equal(model.selectionReady(selection), true, selection.kind);
    assert.deepEqual(model.parseSelection(JSON.parse(JSON.stringify(selection))), selection, selection.kind);
  }
  assert.deepEqual(built[0], { kind: "workspace", membership: "static", pinned: null }, "a new rule defaults to a fixed list");
  assert.equal(built[1].membership, "include_new", "switching between rule kinds keeps the membership");
  assert.equal(built[2].group_id, 5);
});

test("an unfinished selection is flagged and never previewed as ready", () => {
  for (const kind of ["channel_types", "accounts", "rooms"]) {
    const selection = model.selectionOfKind(kind, null, options);
    assert.equal(model.selectionReady(selection), false, kind);
    const flow = {
      version: 1,
      nodes: [{ id: "manual", kind: "manual", x: 0, y: 0 }, { id: "source", kind: "source", x: 0, y: 0, channel_id: null, thread_id: null, selection },
        { id: "window", kind: "window", x: 0, y: 0, days: 1 }],
      edges: [{ source: "manual", target: "source", branch: null }, { source: "source", target: "window", branch: null }],
    };
    assert.deepEqual(workflowIssues(flow).map(issue => issue.code), ["selection"], kind);
  }
  assert.equal(model.selectionReady(model.selectionOfKind("account_group", null, { accounts: [], groups: [] })), false,
    "no group to choose leaves the group unset");
});

test("any edit to a rule drops its published pin, and toggles add then remove", () => {
  const published = { kind: "channel_types", membership: "static", channel_types: ["line"], pinned: [11] };
  assert.deepEqual(model.withMembership(published, "include_new"), { ...published, membership: "include_new", pinned: null });
  assert.deepEqual(model.toggleChannelType(published, "web_chat"), { ...published, channel_types: ["line", "web_chat"], pinned: null });
  assert.deepEqual(model.toggleChannelType({ ...published, channel_types: ["web_chat"] }, "line").channel_types, ["line", "web_chat"],
    "types keep one order so the same choice previews once");
  assert.equal(model.selectionOfKind("workspace", published, options).pinned, null);
  const accounts = { kind: "accounts", channel_ids: [11] };
  assert.equal(model.withMembership(accounts, "include_new"), accounts, "an explicit list has no membership");
  assert.deepEqual(model.toggleAccount(model.toggleAccount(accounts, 12), 11), { kind: "accounts", channel_ids: [12] });
  const rooms = model.toggleRoom({ kind: "rooms", rooms: [{ channel_id: 11, room_id: 1 }] }, 12, 1);
  assert.deepEqual(model.toggleRoom(rooms, 11, 1), { kind: "rooms", rooms: [{ channel_id: 12, room_id: 1 }] },
    "the same room id in another account is a different room");
  assert.deepEqual(model.selectionOfKind("accounts", { kind: "rooms", rooms: [{ channel_id: 11, room_id: 1 }, { channel_id: 11, room_id: 2 }] }, options),
    { kind: "accounts", channel_ids: [11] });
});

test("the preview response parses into accounts, rooms, exclusions and totals", () => {
  const partial = model.parseSourcePreview(previewBody({
    complete: false, pinned: null, membership: "include_new",
    excluded: [{ channel_id: 13, channel_type: null, name: null, room_id: null, reason: "no_permission" },
      { channel_id: 12, channel_type: "whatsapp", name: "WA 1", room_id: 9, reason: "room_not_found" }],
  }));
  assert.deepEqual(partial.accounts[1], { id: 12, type: "whatsapp", name: "WA 1", rooms: 1, messages: 1, selectedRooms: [{ id: 3, name: null }] });
  assert.deepEqual(partial.excluded, [{ channelId: 13, type: null, name: null, roomId: null, reason: "no_permission" },
    { channelId: 12, type: "whatsapp", name: "WA 1", roomId: 9, reason: "room_not_found" }]);
  assert.deepEqual(partial.totals, { accounts: 2, rooms: 3, messages: 5 });
  assert.equal(model.previewBlocker(partial), "partial");
  assert.equal(model.previewBlocker(model.parseSourcePreview(previewBody({ accounts: [], pinned: [], totals: { accounts: 0, rooms: 0, messages: 0 } }))), "empty");
  assert.equal(model.previewBlocker(model.parseSourcePreview(previewBody())), null);
  for (const broken of [
    previewBody({ excluded: [{ channel_id: 1, channel_type: null, name: null, room_id: null, reason: "gone" }] }),
    previewBody({ totals: { accounts: -1, rooms: 0, messages: 0 } }),
    previewBody({ accounts: [{ channel_id: 11, channel_type: "sms", name: "x", messages: 0, rooms: 0, selected_rooms: null }] }),
    previewBody({ membership: "sometimes" }),
  ]) assert.throws(() => model.parseSourcePreview(broken));
});

test("publishing pins a fixed list to exactly the previewed accounts and leaves other selections as previewed", () => {
  const preview = model.parseSourcePreview(previewBody());
  const draft = { kind: "workspace", membership: "static", pinned: null };
  assert.deepEqual(model.publishedSelection(draft, preview), { ...draft, pinned: [11, 12] });
  for (const selection of [{ kind: "workspace", membership: "include_new", pinned: null },
    { kind: "workspace", membership: "static", pinned: [11] }, { kind: "accounts", channel_ids: [11, 12] }]) {
    assert.equal(model.publishedSelection(selection, preview), selection);
  }
});

test("removing unreadable items keeps only what the preview could read", () => {
  const preview = model.parseSourcePreview(previewBody({
    complete: false,
    excluded: [{ channel_id: 13, channel_type: null, name: null, room_id: null, reason: "no_permission" },
      { channel_id: 12, channel_type: "whatsapp", name: "WA 1", room_id: 9, reason: "room_not_found" }],
  }));
  assert.deepEqual(model.dropExcluded({ kind: "accounts", channel_ids: [11, 13] }, preview), { kind: "accounts", channel_ids: [11] });
  assert.deepEqual(model.dropExcluded({ kind: "rooms", rooms: [{ channel_id: 12, room_id: 9 }, { channel_id: 12, room_id: 3 }, { channel_id: 13, room_id: 3 }] }, preview),
    { kind: "rooms", rooms: [{ channel_id: 12, room_id: 3 }] });
  assert.deepEqual(model.dropExcluded({ kind: "workspace", membership: "static", pinned: [11, 13] }, preview),
    { kind: "workspace", membership: "static", pinned: null }, "a lost pinned account is fixed by pinning again");
  assert.equal(model.dropExcluded({ kind: "account_group", membership: "include_new", pinned: null, group_id: 5 }, preview), null);
  assert.equal(model.dropExcluded({ kind: "accounts", channel_ids: [13] }, preview), null, "never leaves an empty list");
  assert.equal(model.dropExcluded({ kind: "accounts", channel_ids: [11] }, model.parseSourcePreview(previewBody())), null);
});

test("picker options and rooms parse only well-formed accounts", () => {
  assert.deepEqual(model.parseSourceOptions({
    accounts: [{ channel_id: 12, channel_type: "whatsapp", name: "WA 1", group_id: 5 }, { channel_id: 14, channel_type: "web_chat", name: "Web", group_id: null }],
    groups: [{ id: 5, name: "Sales WABA" }],
  }), { accounts: [{ id: 12, type: "whatsapp", name: "WA 1", groupId: 5 }, { id: 14, type: "web_chat", name: "Web", groupId: null }], groups: [{ id: 5, name: "Sales WABA" }] });
  assert.throws(() => model.parseSourceOptions({ accounts: [{ channel_id: 1, channel_type: "fax", name: "x", group_id: null }], groups: [] }));
  assert.deepEqual(model.parseSourceRooms({ items: [{ id: 3, name: null, kind: null }, { id: 4, name: "G", kind: "group" }], next_after: 4 }),
    { items: [{ id: 3, name: null, kind: null }, { id: 4, name: "G", kind: "group" }], next: 4 });
  assert.throws(() => model.parseSourceRooms({ items: [{ id: 3, name: null, kind: "channel" }], next_after: null }));
});

test("workspace ownership stays distinct from both personal and delegated workflows", () => {
  const base = { id: 3, name: "Weekly", revision: 1, definition: model.initialDefinition() };
  assert.equal(model.parseWorkflow(base).scope, undefined);
  assert.throws(() => model.parseWorkflow({ ...base, workspace_id: 11 }));
  assert.deepEqual(model.parseWorkflow({ ...base, workspace_id: 11, channel_id: null }).scope,
    { workspaceId: 11, channelId: null });
  assert.deepEqual(model.parseWorkflow({ ...base, workspace_id: 11, channel_id: 22 }).scope,
    { workspaceId: 11, channelId: 22 });
  assert.deepEqual(model.channelSelection(null, null), { kind: "workspace", membership: "static", pinned: null });
  assert.deepEqual(model.channelSelection(22, null), { kind: "accounts", channel_ids: [22] });
});
