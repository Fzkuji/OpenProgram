/** Project only the fields the terminal displays. A malformed result is
 * distinct from a valid empty collection and from an acknowledged change. */
type Row = Record<string, unknown>;
const row = (value: unknown): value is Row =>
  typeof value === 'object' && value !== null && !Array.isArray(value);
const field = (value: unknown): value is string =>
  typeof value === 'string' && !/[\p{Cc}\u202a-\u202e\u2066-\u2069]/u.test(value);
const label = (value: unknown): value is string => field(value) && !!value.trim();

const publicCodes = new Set([
  'INVALID_ARGUMENT', 'lan_port_taken', 'no_local_network', 'unknown_harness',
  'harness_unavailable', 'branch_config_conflict', 'missing_agent',
]);

// Authorization errors, server messages and transport exceptions can
// contain credentials. Never display an arbitrary body or exception.
export function httpError(status: number, body: unknown): string {
  const reason = row(body) && (row(body.error) ? body.error.code : body.error ?? body.detail);
  return 'HTTP ' + status + (typeof reason === 'string' && publicCodes.has(reason) ? ' ' + reason : '');
}

export function modelRows(body: unknown, filter: string): string[][] | null {
  if (!row(body) || !Array.isArray(body.models)) return null;
  const rows: string[][] = [];
  for (const model of body.models) {
    if (!row(model) || !label(model.provider) || !label(model.id)
      || (model.name != null && !field(model.name))
      || (model.default !== undefined && typeof model.default !== 'boolean')) return null;
    if (model.provider.toLowerCase().includes(filter)) {
      rows.push([model.provider + '/' + model.id, model.name || '-', model.default ? 'default' : '']);
    }
  }
  return rows;
}

export function voiceStatus(body: unknown): string | null {
  if (!row(body) || !label(body.engine) || !label(body.language) || !field(body.model)
    || (body.resolved_engine !== null && !label(body.resolved_engine))
    || (body.resolved_model !== undefined && !field(body.resolved_model))) return null;
  const resolved = body.resolved_engine ?? 'unavailable';
  const model = body.resolved_model || body.model || '-';
  // Absent from an older Worker.
  const reader = row(body.speech) && label(body.speech.provider) ? body.speech.provider : '';
  const aloud = reader === 'none' ? 'the system voice of the App and the browser' : reader;
  return 'Voice engine: ' + body.engine + ' (resolved: ' + resolved + ')\nLanguage: ' + body.language + '  Model: ' + model
    + (aloud ? '\nReplies are read aloud with ' + aloud + '.' : '')
    + '\nTalk with the assistant in the App or the browser; this terminal does not open the microphone.';
}

export function taskRows(body: unknown): string[][] | null {
  if (!Array.isArray(body)) return null;
  const rows: string[][] = [];
  for (const task of body) {
    if (!row(task) || !label(task.id) || !label(task.title) || !label(task.type)
      || typeof task.enabled !== 'boolean') return null;
    const when = task.cron ?? task.run_at ?? '-';
    if (!field(when)) return null;
    rows.push([task.id, task.enabled ? 'on' : 'off', task.type, when, task.title]);
  }
  return rows;
}

export function taskChange(body: unknown, id: string, enabled: boolean): string | null {
  if (!row(body) || !label(body.id) || body.id !== id || body.enabled !== enabled) return null;
  return 'Scheduled task ' + id + (enabled ? ' enabled.' : ' disabled.');
}

function windowUsage(windows: unknown, title: 'name' | 'label'): string | null {
  if (!Array.isArray(windows)) return null;
  const cells: string[] = [];
  for (const window of windows) {
    if (!row(window)) return null;
    const name = window[title] || window.limit_key;
    const used = window.used_fraction;
    if (!label(name) || (used !== null && (typeof used !== 'number' || !Number.isFinite(used)
      || used < 0 || used > 1))) return null;
    cells.push(name + ' ' + (used === null ? 'unknown' : Math.round(used * 100) + '%'));
  }
  return cells.join(' ');
}

// The gateway's preformatted text includes account names and email addresses.
// Rebuild the status from its public model and window fields.
export function gatewayStatus(body: unknown): string | null {
  if (!row(body) || !field(body.model) || typeof body.text !== 'string' || !Array.isArray(body.accounts)) return null;
  if (!body.model && !body.accounts.length && body.text.trim()) return null;
  const lines: string[] = body.model ? ['Model: ' + body.model] : [];
  for (const card of body.accounts) {
    if (!row(card) || !label(card.provider)) return null;
    const usage = windowUsage(card.windows, 'name');
    if (!usage) return null;
    lines.push(card.provider + (card.last === true ? '* ' : ' ') + usage);
  }
  return lines.join('\n') || 'No gateway status available.';
}

export function gatewayQuotas(body: unknown): string | null {
  if (!row(body) || body.object !== 'list' || !Array.isArray(body.data) || !Array.isArray(body.search)) return null;
  const lines: string[] = [];
  for (const card of body.data) {
    if (!row(card) || !label(card.provider)) return null;
    const usage = windowUsage(card.limits, 'label');
    if (usage === null || (!usage && !card.read_error)) return null;
    lines.push(card.provider + ' ' + (usage || 'unavailable') + (card.stale === true ? ' (stale)' : ''));
  }
  for (const search of body.search) {
    if (!row(search) || !label(search.service) || typeof search.known !== 'boolean') return null;
    if (!search.known) {
      lines.push(search.service + ' unknown');
      continue;
    }
    if (!Number.isFinite(search.used) || !Number.isFinite(search.limit)) return null;
    lines.push(search.service + ' ' + search.used + '/' + (search.unlimited === true ? 'unlimited' : search.limit));
  }
  return lines.join('\n') || 'No gateway quotas available.';
}

function publicOrigin(value: unknown): string | null {
  if (!label(value)) return null;
  try {
    const url = new URL(value);
    if (!['http:', 'https:'].includes(url.protocol) || url.username || url.password
      || url.pathname !== '/' || url.search || url.hash) return null;
    return url.origin;
  } catch { return null; }
}

const states = new Set(['off', 'starting', 'needs_login', 'needs_funnel', 'running', 'error']);

export function remoteStatus(body: unknown, change?: { target: 'lan' | 'anywhere'; on: boolean }): string | null {
  if (!row(body) || !row(body.lan) || !row(body.anywhere)) return null;
  const { lan, anywhere } = body;
  if (typeof lan.on !== 'boolean' || typeof anywhere.on !== 'boolean'
    || !label(anywhere.state) || !states.has(anywhere.state)) return null;
  const local = publicOrigin(lan.address);
  const remote = anywhere.state === 'running' ? publicOrigin(anywhere.address) : null;
  if ((lan.on && !local) || (anywhere.state === 'running' && !remote)) return null;
  const reportsOn = anywhere.state !== 'off';
  if (anywhere.on !== reportsOn) return null;
  if (change && (change.target === 'lan' ? lan.on : anywhere.on) !== change.on) return null;
  const lines = [
    'LAN (Same Wi-Fi): ' + (lan.on ? 'on' : 'off') + ' (' + (local ?? '-') + ')',
    'Anywhere: state=' + anywhere.state + ' (' + (remote ?? '-') + ')',
  ];
  switch (anywhere.state) {
    case 'starting': lines.push('Check /remote-access status for progress.'); break;
    case 'needs_login': lines.push('Sign in under Settings → Devices.'); break;
    case 'needs_funnel': lines.push('Finish setting up Anywhere under Settings → Devices.'); break;
    case 'error': lines.push('Anywhere failed. Check Settings → Devices.'); break;
  }
  return lines.join('\n');
}
