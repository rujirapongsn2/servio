import { localModule } from './helpers/local-module.mjs';
import test from 'node:test';
import assert from 'node:assert/strict';
import fs from 'node:fs';
import path from 'node:path';
import vm from 'node:vm';
import { fileURLToPath } from 'node:url';
import ts from 'typescript';

const root = path.resolve(path.dirname(fileURLToPath(import.meta.url)), '..');
const inbox = localModule('@/lib/convohub-inbox');

function load(file, mocks) {
  const filename = path.join(root, file);
  const source = ts.transpileModule(fs.readFileSync(filename, 'utf8'), { compilerOptions: { module: ts.ModuleKind.CommonJS, jsx: ts.JsxEmit.ReactJSX } }).outputText;
  const exports = {};
  vm.runInThisContext(`(function(require,exports){${source}\n})`, { filename })((name) => Object.hasOwn(mocks, name) ? mocks[name] : localModule(name), exports);
  return exports;
}

const number = { workspace_id: 7, workspace_name: 'Shop A', channel_id: 41, account_id: 3, name: 'Sales',
  display_phone_number: '+66 81 234 5678', account_name: 'Sales WhatsApp', enabled: true, role: 'operator' };

test('a WhatsApp number lists rooms under the number but opens a room by thread alone', () => {
  const [parsed] = inbox.parseWhatsAppNumbers([number]);
  assert.equal(parsed.key, 'whatsapp:41');
  assert.equal(parsed.queuePath, '/workspaces/7/whatsapp/channels/41/conversations');
  assert.equal(parsed.threadsPath, '/workspaces/7/whatsapp/threads');
  assert.equal(parsed.templatesPath, '/workspaces/7/whatsapp/accounts/3/templates');
  assert.equal(parsed.label, 'Sales · +66 81 234 5678 · Sales WhatsApp', 'staff see which number answers');
  assert.equal(inbox.parseWhatsAppNumbers([{ ...number, display_phone_number: null, name: 'Sales WhatsApp' }])[0].label, 'Sales WhatsApp');
  assert.throws(() => inbox.parseWhatsAppNumbers([{ ...number, account_id: undefined }]), /Invalid WhatsApp number/);
});

test('a WhatsApp room link round-trips with its message anchor and rejects broken ids', () => {
  const href = inbox.whatsappRoomHref({ channelId: 41, threadId: 9, messageId: 120 });
  assert.equal(href, '/admin/convohub?whatsapp_channel_id=41&thread_id=9&message_id=120');
  assert.deepEqual(inbox.parseWhatsAppLink(href.slice(href.indexOf('?'))), { channelId: 41, threadId: 9, messageId: 120 });
  assert.deepEqual(inbox.parseWhatsAppLink('?whatsapp_channel_id=41&thread_id=9'), { channelId: 41, threadId: 9 });
  assert.equal(inbox.parseWhatsAppLink('?whatsapp_channel_id=41&thread_id=0'), null);
  assert.equal(inbox.parseWhatsAppLink('?whatsapp_channel_id=41&thread_id=9&message_id=x'), null);
  assert.equal(inbox.parseWhatsAppLink('?line_channel_id=41&thread_id=9&message_id=1'), null, 'LINE links stay with the LINE handler');
});

test('WhatsApp queue and history parse with the LINE parsers and keep the reply window and message types', () => {
  const queue = inbox.parseQueue({ items: [{ id: 9, mode: 'MANUAL', operator: 'somchai', last_message: 'hi', last_at: '2026-12-13T08:00:00Z',
    title: '+66812345678', source_kind: 'user', waiting_count: 1, unread_count: 2 }], next_before: null });
  assert.deepEqual([queue.items[0].id, queue.items[0].unreadCount, queue.items[0].waitingCount], [9, 2, 1]);
  const room = inbox.parseConversation({ mode: 'MANUAL', operator: 'somchai', can_operate: true, can_enable_ai: false, can_reply: true,
    title: '+66812345678', source_kind: 'user', note_count: 0, window_closes_at: '2026-12-14T08:00:00Z', next_before: null,
    messages: [
      { id: 1, role: 'user', sender: null, text: 'photo', at: '2026-12-13T08:00:00Z', message_type: 'image', delivery_status: 'received',
        attachment: { kind: 'image', name: 'a.jpg', status: 'ready', size: 2048 } },
      { id: 2, role: 'assistant', sender: 'somchai', text: '[document]', at: '2026-12-13T08:01:00Z', message_type: 'file', delivery_status: 'read', attachment: null },
    ] });
  assert.equal(room.windowClosesAt, '2026-12-14T08:00:00Z');
  assert.deepEqual(room.messages.map(message => [message.messageType, message.status]), [['image', 'received'], ['file', 'read']]);
  assert.equal(room.messages[0].attachment.kind, 'image');
  assert.equal(inbox.parseConversation({ ...room, mode: 'AI', can_reply: false, operator: null, messages: [], next_before: null }).windowClosesAt, null);
  assert.equal(inbox.whatsappMediaKind('[document]', 'file'), 'document');
  assert.equal(inbox.whatsappMediaKind('[document]', 'text'), null, 'a customer typing "[document]" is just text');
  assert.equal(inbox.whatsappMediaKind('see [image]', 'image'), null, 'a caption is shown as written');
});

test('send results separate delivery, policy refusals and other refusals', () => {
  assert.deepEqual(inbox.parseWhatsAppSend(200, { id: 5, status: 'accepted' }), { kind: 'sent', status: 'accepted' });
  assert.throws(() => inbox.parseWhatsAppSend(200, { status: 'queued' }), /Invalid WhatsApp send result/);
  assert.deepEqual(inbox.parseWhatsAppSend(422, { detail: { reasons: ['window_closed'], alternatives: ['send_template'] } }),
    { kind: 'refused', reasons: ['window_closed'], alternatives: ['send_template'] });
  assert.deepEqual(inbox.parseWhatsAppSend(422, { detail: [{ msg: 'bad caption' }] }), { kind: 'rejected', httpStatus: 422, detail: null });
  assert.deepEqual(inbox.parseWhatsAppSend(409, { detail: 'Take over this conversation before replying' }),
    { kind: 'rejected', httpStatus: 409, detail: 'Take over this conversation before replying' });
  assert.deepEqual(inbox.parseWhatsAppTemplates([
    { id: 1, name: 'order_update', language: 'th', category: 'utility', variables: 2, approved: true },
    { id: 2, name: 'promo', language: 'th', category: 'marketing', variables: 0, approved: false },
  ]).map(template => template.name), ['order_update'], 'only approved templates are offered');
});

test('sending picks the endpoint by kind and explains refusals in plain words', async () => {
  const calls = [];
  const previous = { fetch: globalThis.fetch, localStorage: globalThis.localStorage };
  globalThis.localStorage = { getItem: () => 'token' };
  globalThis.fetch = async (url, init) => { calls.push({ url, init }); return { status: 200, json: async () => ({ status: 'sending' }) }; };
  try {
    const send = load('src/app/admin/convohub/WhatsAppSend.tsx', { '@/lib/api': { getApiBaseUrl: () => 'https://servio.test' } });
    const thread = '/workspaces/7/whatsapp/threads/9';
    assert.deepEqual(await send.sendWhatsApp(thread, { requestId: 'r1', text: 'hello' }), { kind: 'sent', status: 'sending' });
    await send.sendWhatsApp(thread, { requestId: 'r2', template: { name: 'order_update', language: 'th', variables: ['A', 'B'] } });
    await send.sendWhatsApp(thread, { requestId: 'r3', file: new File(['x'], 'v.ogg', { type: 'audio/ogg' }), caption: 'ignored' });
    assert.deepEqual(calls.map(call => call.url), [`https://servio.test/api/admin${thread}/messages`,
      `https://servio.test/api/admin${thread}/messages`, `https://servio.test/api/admin${thread}/media`]);
    assert.deepEqual(JSON.parse(calls[0].init.body), { request_id: 'r1', text: 'hello' });
    assert.deepEqual(JSON.parse(calls[1].init.body).template.variables, ['A', 'B']);
    const form = calls[2].init.body;
    assert.deepEqual([form.get('kind'), form.get('request_id'), form.get('caption')], ['audio', 'r3', null], 'audio has no caption');
    assert.equal(calls[2].init.headers['Content-Type'], undefined, 'the browser sets the multipart boundary');

    assert.match(send.sendProblem({ kind: 'refused', reasons: ['window_closed'], alternatives: ['send_template'] }, false), /approved template/);
    assert.match(send.sendProblem({ kind: 'refused', reasons: ['opted_out'], alternatives: [] }, true), /ลูกค้าขอไม่รับข้อความ/);
    assert.equal(send.sendProblem({ kind: 'rejected', httpStatus: 409, detail: 'Take over this conversation before replying' }, true), 'รับช่วงห้องนี้ก่อนตอบ');
    assert.equal(send.sendProblem({ kind: 'sent', status: 'accepted' }, false), null);
    assert.match(send.sendProblem({ kind: 'sent', status: 'failed' }, false), /WhatsApp rejected/);
    assert.equal(send.windowOpen('2026-12-14T08:00:00Z', Date.parse('2026-12-14T07:59:00Z')), true);
    assert.equal(send.windowOpen('2026-12-14T08:00:00Z', Date.parse('2026-12-14T08:00:01Z')), false);
    assert.equal(send.windowOpen(null), false, 'a room the customer never wrote in needs a template');
  } finally {
    globalThis.fetch = previous.fetch;
    globalThis.localStorage = previous.localStorage;
  }
});

test('a retried WhatsApp message keeps its request id until the server records a final answer', () => {
  const send = load('src/app/admin/convohub/WhatsAppSend.tsx', {
    react: { useEffect() {}, useState: (value) => [value, () => {}] }, 'lucide-react': {}, '@/components/ui/Button': {},
    '@/lib/api': { getApiBaseUrl: () => '' }, '@/lib/team-workflow': {}, 'react/jsx-runtime': { jsx() {}, jsxs() {} },
  });
  const file = { name: 'a.png', size: 3, lastModified: 1 };
  assert.equal(send.draftKey({ file, caption: 'x' }), send.draftKey({ file: { ...file }, caption: 'x' }), 'the same file again is a retry');
  assert.notEqual(send.draftKey({ file, caption: 'x' }), send.draftKey({ file, caption: 'y' }));
  assert.notEqual(send.draftKey({ template: { name: 'a', language: 'th', variables: ['1'] } }),
    send.draftKey({ template: { name: 'a', language: 'th', variables: ['2'] } }));
  assert.notEqual(send.draftKey({ text: 'hi' }), send.draftKey({ template: { name: 'hi', language: '', variables: [] } }));
  for (const outcome of [{ kind: 'sent', status: 'sending' }, { kind: 'rejected', httpStatus: 502, detail: null },
    { kind: 'rejected', httpStatus: 409, detail: 'Another message to this customer is still being sent' }]) {
    assert.equal(send.settled(outcome), false, `${JSON.stringify(outcome)} may already have reached the customer`);
  }
  for (const outcome of [{ kind: 'sent', status: 'accepted' }, { kind: 'sent', status: 'unconfirmed' },
    { kind: 'refused', reasons: ['opted_out'], alternatives: [] }, { kind: 'rejected', httpStatus: 404, detail: null }]) {
    assert.equal(send.settled(outcome), true);
  }
  assert.match(send.sendProblem({ kind: 'rejected', httpStatus: 504, detail: null }, false), /unconfirmed/,
    'a server error is not reported as safe to resend');
});
