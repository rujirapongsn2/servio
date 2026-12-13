import test from 'node:test';
import assert from 'node:assert/strict';
import { localModule } from './helpers/local-module.mjs';

const session = localModule('@/lib/admin-session');
const reply = (status, challenge) => ({ status, headers: new Headers(challenge ? { 'www-authenticate': challenge } : {}) });
const jwt = exp => `h.${Buffer.from(JSON.stringify({ sub: 'csqa_user', exp })).toString('base64url')}.s`;

test('a challenged 401 from an admin API is a rejected session', () => {
  assert.equal(session.isSessionRejection('https://dev.example/api/admin/convohub/registry', reply(401, 'Bearer')), true);
  assert.equal(session.isSessionRejection('/api/admin/workspaces/3/teams', reply(401, 'Bearer')), true);
});

test('other 401s and other statuses do not end the session', () => {
  assert.equal(session.isSessionRejection('/api/admin/auth/login', reply(401, 'Bearer')), false);
  assert.equal(session.isSessionRejection('/api/admin/auth/change-password', reply(401)), false);
  assert.equal(session.isSessionRejection('/api/admin/team-agents', reply(403, 'Bearer')), false);
  assert.equal(session.isSessionRejection('/api/public/widget', reply(401, 'Bearer')), false);
});

test('token expiry is read from the JWT exp claim', () => {
  const now = 1_800_000_000_000;
  assert.equal(session.tokenExpired(jwt(now / 1000 - 1), now), true);
  assert.equal(session.tokenExpired(jwt(now / 1000 + 60), now), false);
  assert.equal(session.tokenExpired('not-a-jwt', now), false);
});

test('login returns only to admin pages on this site', () => {
  assert.equal(session.loginPathAfterExpiry({ pathname: '/admin/convohub', search: '?view=channels' }),
    '/admin/login?expired=1&next=%2Fadmin%2Fconvohub%3Fview%3Dchannels');
  assert.equal(session.safeNextPath('/admin/convohub?view=channels'), '/admin/convohub?view=channels');
  for (const next of [null, 'https://evil.example', '//evil.example', '/admin//evil', '/admin\\evil', '/admin/login?next=x', '/other'])
    assert.equal(session.safeNextPath(next), null, String(next));
});
