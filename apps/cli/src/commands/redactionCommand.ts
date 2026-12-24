/** `/redaction`: the secrets of this conversation that go to the model provider
 *  as placeholders, and what the model may see of them. No value is shown. */
import type { BackendClient } from '../ws/client.js';
import { errorText, onWorkerChange, plainText, workerJson } from '../utils/workerApi.js';

type Row = { id: string; first: number; label: string; name: string; place: string; allowed: string };
type Secrets = { enabled: boolean; secrets: Row[]; project: { id: string; name: string } };

export const REDACTION_USAGE = 'Usage: /redaction [show ID once|project|always | hide ID]';
const SCOPES = ['once', 'project', 'always'];
const PLACES: Record<string, string> = {
  message: 'your message', reply: 'a reply', tool_result: 'a tool result', instructions: 'the instructions',
  tools: "a tool's description",
};
const path = (session: string) => `/api/session/${encodeURIComponent(session)}/hidden-secrets`;
const called = (row: Row) => `${plainText(row.label)}${row.name ? ` ${plainText(row.name)}` : ''}`;

function state(row: Row, project: string): string {
  switch (row.allowed) {
    case 'once': return 'shown for one reply';
    case 'project': return `shown in ${plainText(project)}`;
    case 'always': return 'always shown';
    default: return 'hidden';
  }
}

const OFF = 'Redact secrets in requests is off: requests hold the real values. '
  + '`openprogram config set privacy.redact_requests true` turns it on.';
const OWN = '`openprogram redaction add NAME` hides a value of your own, such as a password made of plain words.';

export function describeSecrets(view: Secrets): string {
  if (!view.enabled) return OFF;
  if (!view.secrets.length) return `Nothing had to be hidden from the model provider in this conversation.\n${OWN}`;
  const rows = view.secrets.map((row) =>
    `  ${plainText(row.id)}  ${state(row, view.project.name)}  ${called(row)}, in ${PLACES[row.place] ?? 'a request'}`);
  return ['Secrets hidden from the model provider:', ...rows,
    '/redaction show ID once|project|always lets the model see one; /redaction hide ID hides it again.', OWN].join('\n');
}

export function redactionCommand(session: string | undefined, rest: string[], push: (text: string) => void): void {
  if (!session) { push('/redaction needs an active conversation.'); return; }
  const [verb, id, scope] = rest.map((part) => part.toLowerCase());
  let change: { id: string; allow: string } | undefined;
  if (verb === 'show' && id && scope && SCOPES.includes(scope) && rest.length === 3) change = { id, allow: scope };
  else if (verb === 'hide' && id && rest.length === 2) change = { id, allow: '' };
  else if (rest.length) { push(REDACTION_USAGE); return; }
  const request = change
    ? workerJson<Secrets>(`${path(session)}/${encodeURIComponent(change.id)}`, { method: 'POST', body: { allow: change.allow } })
    : workerJson<Secrets>(path(session));
  request.then((view) => push(describeSecrets(view)), (error) => push(`/redaction failed: ${errorText(error).replace(/\.$/, '')}.`));
}

/** How long before the conversation is shown a secret still counts as new: its
 *  first request can leave before the terminal knows the conversation's id. */
const EARLIER_MS = 5000;

/** Says once for each secret hidden from now on that it was. Returns its stop. */
export function announceHiddenSecrets(client: BackendClient, session: string, push: (text: string) => void): () => void {
  const known = new Set<string>();
  const since = Date.now() - EARLIER_MS;
  let stopped = false;
  const read = async () => {
    const view = await workerJson<Secrets>(path(session)).catch(() => undefined);
    if (!view?.secrets || stopped) return;
    const fresh = view.secrets.filter((row) => !known.has(row.id) && row.first * 1000 >= since);
    for (const row of view.secrets) known.add(row.id);
    if (!fresh.length) return;
    const what = fresh.slice(0, 3).map(called).join(', ') + (fresh.length > 3 ? ` and ${fresh.length - 3} more` : '');
    push(`Hidden from the model provider: ${what}. /redaction shows and changes it.`);
  };
  void read();
  const off = onWorkerChange(client, 'hidden_secrets', () => void read());
  return () => { stopped = true; off(); };
}
