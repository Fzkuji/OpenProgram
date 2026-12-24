/**
 * Backend HTTP base + browser opener shared by TUI flows that talk to
 * the worker's REST API (the same FastAPI app the WS rides on).
 *
 * The worker serves WS on `OPENPROGRAM_WS` (e.g. ws://127.0.0.1:18100/ws)
 * and REST on the same host:port. We derive the http base from that so
 * the TUI hits whatever port the user actually launched on — no second
 * config. Falls back to the same default the WS client uses (18100, the
 * single port since the frontend moved onto the backend — see
 * docs/reference/design/cli/single-port.html).
 */
import { spawn } from 'child_process';
import { createHmac, randomBytes } from 'crypto';
import { readFile } from 'fs/promises';
import http from 'http';
import https from 'https';
import { join } from 'path';
import { language } from '../i18n.js';
import { tuiStateDir } from './stateDir.js';

export function backendBase(): string {
  return (
    process.env.OPENPROGRAM_BACKEND_URL
    || process.env.OPENPROGRAM_WS
      ?.replace('wss://', 'https://')
      .replace('ws://', 'http://')
      .replace(/\/ws$/, '')
    || 'http://127.0.0.1:18100'
  );
}

/**
 * Owner token for the backend, handed down by the Python launcher through
 * the environment (openprogram/interfaces/cli/ink.py) and renewed there
 * (`renewBackendToken`). Empty when the TUI was started without a verified
 * backend endpoint.
 */
export function backendToken(): string {
  return process.env.OPENPROGRAM_BACKEND_TOKEN ?? '';
}

/**
 * Take the token of a Worker that started again: it writes a new one at every
 * start. As at launch (`resolve_backend_endpoint`), the token is used only once
 * the listener has proven that it holds the same one; until then the old one stays.
 */
export async function renewBackendToken(): Promise<void> {
  const current = backendToken();
  if (!current) return;
  try {
    const token = (await readFile(join(tuiStateDir(), 'web', 'token'), 'ascii')).trim();
    const key = Buffer.from(token, 'base64url');
    if (token === current || key.length !== 32) return;
    const nonce = randomBytes(32);
    const answer = await fetch(`${backendBase()}/api/auth/challenge?nonce=${nonce.toString('base64url')}`, {
      redirect: 'error', signal: AbortSignal.timeout(1000),
    });
    const { proof } = await answer.json() as { proof?: unknown };
    // The message of `create_owner_challenge_proof`, which ends with an empty revision.
    const expected = createHmac('sha256', key).update('openprogram-web-challenge-v1\0').update(nonce).update('\0').digest('base64url');
    if (proof === expected) process.env.OPENPROGRAM_BACKEND_TOKEN = token;
  } catch {
    // No Worker yet: the next attempt to connect asks again.
  }
}

/** Authorization + Origin headers for one backend request, or {} when
 *  there is no token to send. */
export function backendAuthHeaders(): Record<string, string> {
  const token = backendToken();
  if (!token) return {};
  // The Worker answers in this interface's language.
  const headers: Record<string, string> = { Authorization: `Bearer ${token}`, 'Accept-Language': language() };
  const origin = process.env.OPENPROGRAM_BACKEND_ORIGIN;
  if (origin) headers.Origin = origin;
  return headers;
}

/** True only when `url` addresses the configured backend itself — same
 *  origin AND under the backend base path. Anything else (a provider API,
 *  a docs link, an attacker-supplied URL) must never see the token. */
export function isBackendUrl(url: string): boolean {
  let target: URL;
  let base: URL;
  try {
    base = new URL(backendBase());
    // Absolute only. A relative URL would resolve against the backend and
    // so always "match", which would make the check useless as a guard.
    target = new URL(
      url.replace(/^ws:\/\//, 'http://').replace(/^wss:\/\//, 'https://'),
    );
  } catch {
    return false;
  }
  if (target.origin !== base.origin) return false;
  const prefix = base.pathname.replace(/\/$/, '');
  return target.pathname === prefix || target.pathname.startsWith(`${prefix}/`);
}

/**
 * `fetch` for backend calls. Attaches the owner token ONLY when the
 * resolved URL is the backend itself; for any other host the request goes
 * out untouched, so a redirect or a mistyped base can never leak the
 * credential.
 */
export async function backendFetch(
  url: string,
  init: RequestInit = {},
): Promise<Response> {
  const authorized = isBackendUrl(url);
  return fetch(url, {
    ...init,
    headers: authorizedHeaders(authorized, init.headers),
    // A redirect off the backend would replay the Authorization header at
    // the new host; refuse to follow instead.
    redirect: authorized ? 'error' : (init.redirect ?? 'follow'),
  });
}

function authorizedHeaders(authorized: boolean, given?: RequestInit['headers']): Headers {
  const headers = new Headers(given);
  if (authorized) {
    for (const [name, value] of Object.entries(backendAuthHeaders())) headers.set(name, value);
  } else {
    headers.delete('Authorization');
  }
  return headers;
}

/** Node's `fetch` ends a request whose answer has not begun after 300 seconds, whatever its signal allows. */
export const FETCH_LIMIT_MS = 300_000;

/** `backendFetch` for a request whose answer can begin later than that: only `signal` ends it. */
export function backendRequest(
  url: string, { method, headers, body, signal }: { method?: string; headers?: RequestInit['headers']; body?: string; signal?: AbortSignal } = {},
): Promise<Response> {
  return new Promise((resolve, reject) => {
    const request = (new URL(url).protocol === 'https:' ? https : http).request(url, {
      method, signal, headers: Object.fromEntries(authorizedHeaders(isBackendUrl(url), headers)),
    }, (answer) => {
      const read: Buffer[] = [];
      answer.on('data', (part: Buffer) => read.push(part));
      answer.on('error', reject);
      answer.on('end', () => resolve(new Response(read.length ? Buffer.concat(read) : null, { status: answer.statusCode })));
    });
    request.on('error', reject);
    request.end(body);
  });
}

/**
 * Browser URL for the web UI, and the fragment-bootstrap URL that carries
 * the owner token past the login wall. Mirrors
 * `webui.owner_auth.build_owner_auth_url`: the token goes in the fragment,
 * which browsers never send to a server, and only ever onto the effective
 * Origin the launcher verified. `display` stays token-free so it can be
 * printed; `bootstrap` is only ever handed to the browser opener.
 */
export function webUiUrls(): { display: string; bootstrap: string } | null {
  const origin = process.env.OPENPROGRAM_BACKEND_ORIGIN;
  const token = backendToken();
  if (!origin) return null;
  if (!token) return { display: origin, bootstrap: origin };
  return { display: origin, bootstrap: `${origin}/#token=${token}` };
}

/**
 * Best-effort open a URL in the user's browser. Detached + unref'd so it
 * never blocks the Ink render loop; silently no-ops if the opener isn't
 * available (the caller always also prints the URL as a fallback).
 */
export function openInBrowser(
  url: string,
  launch: BrowserLauncher = spawn,
  platform: NodeJS.Platform = process.platform,
): void {
  const [opener, args] = browserOpenCommand(url, platform);
  try {
    const child = launch(opener, [...args], {
      stdio: 'ignore',
      detached: true,
      windowsHide: true,
    });
    // A missing opener is reported as an 'error' event after spawn returns;
    // with no listener Node raises it and the TUI exits.
    child.on('error', () => { /* URL is printed by the caller as a fallback */ });
    child.unref();
  } catch {
    /* ignore — URL is printed by the caller as a fallback */
  }
}

type BrowserLauncher = (
  command: string,
  args: string[],
  options: { stdio: 'ignore'; detached: boolean; windowsHide: boolean },
) => { on(event: 'error', listener: (error: Error) => void): unknown; unref(): void };

/**
 * The program that hands a URL to the user's default browser. `start` is a
 * cmd.exe builtin, not a program Node can spawn, and going through cmd.exe
 * would let `&` in a URL end the command; the URL handler takes it as one
 * argument.
 */
export function browserOpenCommand(
  url: string,
  platform: NodeJS.Platform = process.platform,
): readonly [command: string, args: readonly string[]] {
  if (platform === 'darwin') return ['open', [url]];
  if (platform === 'win32') return ['rundll32', ['url.dll,FileProtocolHandler', url]];
  return ['xdg-open', [url]];
}
