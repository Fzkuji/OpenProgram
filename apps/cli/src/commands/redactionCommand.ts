/** `/redaction`: the secrets of this conversation that go to the model provider
 *  as placeholders, and what the model may see of them. No value is shown. */
import type { BackendClient } from '../ws/client.js';
import { errorText, onWorkerChange, plainText, workerJson } from '../utils/workerApi.js';
import { tr } from '../i18n.js';

type Row = { id: string; first: number; label: string; name: string; place: string; allowed: string };
type Secrets = { enabled: boolean; secrets: Row[]; project: { id: string; name: string } };

export const REDACTION_USAGE = () => tr('Usage: /redaction [show ID once|project|always | hide ID]', '用法：/redaction [show ID once|project|always | hide ID]');
const SCOPES = ['once', 'project', 'always'];
const PLACES: Record<string, string> = {
  get message() { return tr('your message', '你的消息'); }, get reply() { return tr('a reply', '回复'); }, get tool_result() { return tr('a tool result', '工具结果'); }, get instructions() { return tr('the instructions', '指令'); },
  get tools() { return tr("a tool's description", '工具说明'); },
};
const path = (session: string) => `/api/session/${encodeURIComponent(session)}/hidden-secrets`;
const called = (row: Row) => `${plainText(row.label)}${row.name ? ` ${plainText(row.name)}` : ''}`;

function state(row: Row, project: string): string {
  switch (row.allowed) {
    case 'once': return tr('shown for one reply', '仅在一次回复中显示');
    case 'project': return tr(`shown in ${plainText(project)}`, `在 ${plainText(project)} 中显示`);
    case 'always': return tr('always shown', '始终显示');
    default: return tr('hidden', '已隐藏');
  }
}

const OFF = () => tr('Redact secrets in requests is off: requests hold the real values. ', '“隐去请求中的机密”已关闭：请求中包含真实值。\n')
  + tr('`openprogram config set privacy.redact_requests true` turns it on.', '用 `openprogram config set privacy.redact_requests true` 打开。');
const OWN = () => tr('`openprogram redaction add NAME` hides a value of your own, such as a password made of plain words.', '用 `openprogram redaction add NAME` 隐藏你自己的值，例如由普通单词组成的密码。');

export function describeSecrets(view: Secrets): string {
  if (!view.enabled) return OFF();
  if (!view.secrets.length) return tr(`Nothing had to be hidden from the model provider in this conversation.\n${OWN()}`, `此对话中没有需要对模型服务商隐藏的内容。\n${OWN()}`);
  const rows = view.secrets.map((row) =>
    tr(`  ${plainText(row.id)}  ${state(row, view.project.name)}  ${called(row)}, in ${PLACES[row.place] ?? tr('a request', '请求')}`, `  ${plainText(row.id)}  ${state(row, view.project.name)}  ${called(row)}，位于${PLACES[row.place] ?? tr('a request', '请求')}`));
  return [tr('Secrets hidden from the model provider:', '对模型服务商隐藏的机密：'), ...rows,
    tr('/redaction show ID once|project|always lets the model see one; /redaction hide ID hides it again.', '/redaction show ID once|project|always 允许模型看到某一项；/redaction hide ID 重新隐藏。'), OWN()].join('\n');
}

export function redactionCommand(session: string | undefined, rest: string[], push: (text: string) => void): void {
  if (!session) { push(tr('/redaction needs an active conversation.', '/redaction 需要一个活动对话。')); return; }
  const [verb, id, scope] = rest.map((part) => part.toLowerCase());
  let change: { id: string; allow: string } | undefined;
  if (verb === 'show' && id && scope && SCOPES.includes(scope) && rest.length === 3) change = { id, allow: scope };
  else if (verb === 'hide' && id && rest.length === 2) change = { id, allow: '' };
  else if (rest.length) { push(REDACTION_USAGE()); return; }
  const request = change
    ? workerJson<Secrets>(`${path(session)}/${encodeURIComponent(change.id)}`, { method: 'POST', body: { allow: change.allow } })
    : workerJson<Secrets>(path(session));
  request.then((view) => push(describeSecrets(view)), (error) => push(tr(`/redaction failed: ${errorText(error).replace(/\.$/, '')}.`, `/redaction 失败：${errorText(error).replace(/\.$/, '')}。`)));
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
    const what = fresh.slice(0, 3).map(called).join(', ') + (fresh.length > 3 ? tr(` and ${fresh.length - 3} more`, ` 等另外 ${fresh.length - 3} 项`) : '');
    push(tr(`Hidden from the model provider: ${what}. /redaction shows and changes it.`, `已对模型服务商隐藏：${what}。/redaction 可查看和更改。`));
  };
  void read();
  const off = onWorkerChange(client, 'hidden_secrets', () => void read());
  return () => { stopped = true; off(); };
}
