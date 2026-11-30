import test from 'node:test';
import assert from 'node:assert/strict';
import { localModule } from './helpers/local-module.mjs';

const people = localModule('@/app/admin/people-access/people');

test('one person with several channels becomes one row with every channel', () => {
  const rows = [
    { username: 'owner', role: 'owner', channelId: null },
    { username: 'somchai', role: 'operator', channelId: 1 },
    { username: 'somchai', role: 'viewer', channelId: 2 },
    { username: 'anan', role: 'manager', channelId: 1 },
  ];
  const grouped = people.groupPeople(rows, []);
  assert.deepEqual(grouped.map(person => person.username), ['owner', 'anan', 'somchai']);
  assert.equal(grouped[0].owner, true);
  assert.deepEqual(grouped[2].access, { 1: 'operator', 2: 'viewer' });
});

test('pending invitations group by person and show the earliest expiry', () => {
  const grouped = people.groupPeople([], [
    { id: 9, channelId: 1, username: 'nok', role: 'operator', expiresAt: '2026-12-01T10:00:00+00:00' },
    { id: 8, channelId: 2, username: 'nok', role: 'viewer', expiresAt: '2026-12-01T09:00:00+00:00' },
  ]);
  assert.equal(grouped.length, 1);
  assert.equal(grouped[0].pending.expiresAt, '2026-12-01T09:00:00+00:00');
  assert.deepEqual(grouped[0].pending.invitations.map(row => row.id), [9, 8]);
  assert.deepEqual(grouped[0].access, {});
});

test('saving access only touches channels the editor manages and that changed', () => {
  const before = { 1: 'operator', 2: 'viewer', 3: 'manager' };
  const after = { 1: 'manager', 3: 'manager', 4: 'viewer' };
  assert.deepEqual(people.planAccessChanges(before, after, [1, 2, 4]), [
    { channelId: 1, role: 'manager' }, { channelId: 2, role: null }, { channelId: 4, role: 'viewer' },
  ]);
  assert.deepEqual(people.planAccessChanges(before, before, [1, 2, 3]), []);
});
