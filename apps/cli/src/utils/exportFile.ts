/** `/export` as HTML or PDF: the Worker draws the page, the terminal writes the file. */
import { writeFileSync } from 'node:fs';
import { backendBase, backendRequest } from './backend.js';
import { language, tr } from '../i18n.js';
import { plainText } from './workerApi.js';

/** A PDF is printed by a browser, which takes up to two minutes. */
const LIMIT_MS = 150_000;

export async function exportRendered(sessionId: string, format: 'html' | 'pdf', path: string): Promise<string> {
  const answer = await backendRequest(
    `${backendBase()}/api/sessions/${encodeURIComponent(sessionId)}/export?format=${format}&language=${language()}`, { signal: AbortSignal.timeout(LIMIT_MS) });
  if (!answer.ok) {
    const said = await answer.json().catch(() => ({})) as { error?: unknown; message_zh?: unknown; detail?: unknown };
    throw new Error(tr('', plainText(said.message_zh)) || plainText(said.error) || plainText(said.detail) || `HTTP ${answer.status}`);
  }
  writeFileSync(path, Buffer.from(await answer.arrayBuffer()));
  return path;
}
