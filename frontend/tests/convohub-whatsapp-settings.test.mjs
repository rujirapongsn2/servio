import { localModule } from './helpers/local-module.mjs';
import test from 'node:test';
import assert from 'node:assert/strict';

const settings = localModule('@/lib/convohub-whatsapp');
const inbox = localModule('@/lib/convohub-inbox');

const account = { id: 3, name: 'Shop A WhatsApp', waba_id: '1029384756', enabled: true, credential_version: 2,
  credentials_available: true, has_previous_secret: true, last_webhook_at: null, graph_version: 'v27.0',
  webhook_path: '/api/public/convohub/whatsapp/3/webhook',
  numbers: [{ channel_id: 41, name: 'Sales', phone_number_id: '5551234', display_phone_number: '+66812345678' }] };

test('an account parses into what the owner sees, never a secret', () => {
  const parsed = settings.parseWhatsAppAccount(account);
  assert.deepEqual(parsed, { id: 3, name: 'Shop A WhatsApp', wabaId: '1029384756', enabled: true, credentialVersion: 2,
    credentialsAvailable: true, hasPreviousSecret: true, lastWebhookAt: null, webhookPath: '/api/public/convohub/whatsapp/3/webhook',
    numbers: [{ channelId: 41, name: 'Sales', phoneNumberId: '5551234', displayPhoneNumber: '+66812345678' }] });
  assert.equal(settings.parseWhatsAppAccounts([account, { ...account, id: 4, webhook_path: '/api/public/convohub/whatsapp/4/webhook' }]).length, 2);
  assert.throws(() => settings.parseWhatsAppAccount({ ...account, webhook_path: '/api/public/convohub/whatsapp/9/webhook' }),
    /Invalid WhatsApp account/, 'a webhook URL for another account is never shown');
  assert.throws(() => settings.parseWhatsAppAccount({ ...account, credentials_available: undefined }), /Invalid WhatsApp account/);
  assert.throws(() => settings.parseWhatsAppAccount({ ...account, numbers: [{ ...account.numbers[0], channel_id: 0 }] }), /Invalid WhatsApp number/);
});

test('credential rotation sends only the fields the owner filled in, with the version it read', () => {
  assert.equal(settings.credentialUpdate(2, { appSecret: '', accessToken: '  ', verifyToken: '' }), null, 'nothing to save');
  assert.deepEqual(settings.credentialUpdate(2, { appSecret: ' new-app-secret-123456 ', accessToken: '', verifyToken: '' }),
    { credential_version: 2, app_secret: 'new-app-secret-123456' });
  assert.deepEqual(settings.credentialUpdate(5, { appSecret: '', accessToken: 'token-1234567890abcdef', verifyToken: 'verify-1234567890abc' }),
    { credential_version: 5, access_token: 'token-1234567890abcdef', verify_token: 'verify-1234567890abc' });
});

test('settings requests go to the Workspace routes the API serves', () => {
  const paths = settings.whatsappPaths(7);
  assert.equal(paths.accounts, '/workspaces/7/whatsapp/accounts');
  assert.equal(paths.credentials(3), '/workspaces/7/whatsapp/accounts/3/credentials');
  assert.equal(paths.previousSecret(3, 2), '/workspaces/7/whatsapp/accounts/3/previous-secret?credential_version=2');
  assert.equal(paths.number(3, 41), '/workspaces/7/whatsapp/accounts/3/numbers/41');
  assert.equal(paths.template(3, 9), '/workspaces/7/whatsapp/accounts/3/templates/9');
  assert.equal(paths.templates(3), inbox.parseWhatsAppNumbers([{ workspace_id: 7, workspace_name: 'Shop A', channel_id: 41, account_id: 3,
    name: 'Sales', display_phone_number: '+66812345678', account_name: 'Shop A WhatsApp', enabled: true, role: 'owner' }])[0].templatesPath,
    'settings and the reply picker share one template register');
  assert.equal(paths.agent(41), '/workspaces/7/whatsapp/channels/41/agent');
});

test('templates keep unapproved records for the owner and reject unknown categories', () => {
  const rows = settings.parseWhatsAppTemplateRecords([
    { id: 1, name: 'order_update', language: 'th', category: 'utility', variables: 2, approved: true },
    { id: 2, name: 'promo', language: 'en_US', category: 'marketing', variables: 0, approved: false },
  ]);
  assert.deepEqual(rows.map(row => [row.name, row.approved]), [['order_update', true], ['promo', false]]);
  assert.throws(() => settings.parseWhatsAppTemplateRecord({ ...rows[0], category: 'service' }), /Invalid template/);
});

test('a Team Agent binding parses the chosen team and the teams on offer', () => {
  assert.deepEqual(settings.parseWhatsAppAgent({ team_id: null, teams: [{ id: 5, name: 'Support' }] }), { teamId: null, teams: [{ id: 5, name: 'Support' }] });
  assert.equal(settings.parseWhatsAppAgent({ team_id: 5, teams: [{ id: 5, name: 'Support' }] }).teamId, 5);
  assert.throws(() => settings.parseWhatsAppAgent({ team_id: '5', teams: [] }), /Invalid Team Agent binding/);
});

test('managers see numbers from Workspaces they do not own; operators and owned Workspaces are left out', () => {
  const row = { workspace_name: 'W', account_id: 3, name: 'N', display_phone_number: '+66800000000', account_name: 'A', enabled: true };
  const numbers = inbox.parseWhatsAppNumbers([
    { ...row, workspace_id: 7, channel_id: 41, role: 'owner' },
    { ...row, workspace_id: 8, channel_id: 42, role: 'manager' },
    { ...row, workspace_id: 8, channel_id: 43, role: 'operator' },
  ]);
  assert.deepEqual(settings.managedElsewhere(numbers, [7]).map(number => number.channelId), [42]);
  assert.deepEqual(settings.managedElsewhere(numbers, []).map(number => number.channelId), [41, 42]);
});

test('server refusals are explained in plain words and the verify token is long enough for the API', () => {
  assert.match(settings.whatsappSettingsProblem('This WhatsApp phone number is already connected', false), /already connected/);
  assert.match(settings.whatsappSettingsProblem('WhatsApp credentials changed. Reload before saving.', true), /โหลดข้อมูลล่าสุด/);
  assert.equal(settings.whatsappSettingsProblem('Something else', false), null);
  const token = settings.newVerifyToken();
  assert.match(token, /^[0-9a-f]{48}$/);
  assert.notEqual(token, settings.newVerifyToken());
});
