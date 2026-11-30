export const roles = ["manager", "operator", "viewer"] as const;
export type Role = (typeof roles)[number];
export type WorkspaceRole = Role | "owner";
export type Access = Record<number, Role>;
export const isRole = (value: unknown): value is Role => roles.some(role => role === value);
export const isWorkspaceRole = (value: unknown): value is WorkspaceRole => value === "owner" || isRole(value);

type Row = { username: string; role: WorkspaceRole; channelId: number | null };
type Invitation = { id: number; channelId: number; username: string; role: Role; expiresAt: string };
export type TeamPerson = {
  username: string;
  owner: boolean;
  access: Access;
  pending?: { expiresAt: string; invitations: Invitation[] };
};

// The API returns one row per (person, channel); the page shows one row per person.
export function groupPeople(rows: Row[], invitations: Invitation[]): TeamPerson[] {
  const people = new Map<string, TeamPerson>();
  const person = (username: string) => {
    let found = people.get(username);
    if (!found) people.set(username, found = { username, owner: false, access: {} });
    return found;
  };
  for (const row of rows) {
    if (row.role === "owner") person(row.username).owner = true;
    else if (row.channelId !== null) person(row.username).access[row.channelId] = row.role;
  }
  for (const invitation of invitations) {
    const found = person(invitation.username);
    found.pending ??= { expiresAt: invitation.expiresAt, invitations: [] };
    found.pending.invitations.push(invitation);
    if (invitation.expiresAt < found.pending.expiresAt) found.pending.expiresAt = invitation.expiresAt;
  }
  return Array.from(people.values()).sort((a, b) => Number(b.owner) - Number(a.owner) || a.username.localeCompare(b.username));
}

export function planAccessChanges(before: Access, after: Access, channelIds: number[]) {
  return channelIds.flatMap(channelId => before[channelId] === after[channelId] ? []
    : [{ channelId, role: after[channelId] ?? null }]);
}
