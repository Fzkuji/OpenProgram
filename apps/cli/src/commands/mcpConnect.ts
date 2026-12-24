/**
 * Connecting an MCP server from the terminal. A remote server can wait for a
 * sign-in in the browser: the request stays open meanwhile, and the server's
 * own record names the page to open (`sign_in_url`,
 * openprogram/extensions/mcp/registry.py). The Worker opens a browser when it
 * has one; the address is written here for any other case.
 */
import { concernsClient } from '../../../web/components/mcp/mcp-words.ts';
import { errorText, plainText, workerJson } from '../utils/workerApi.js';
import { tr } from '../i18n.js';

export interface McpServer {
  name: string;
  enabled: boolean;
  ready: boolean;
  /** Not running; the first call of one of its tools starts it. */
  standby?: boolean;
  error: string | null;
  error_kind?: string | null;
  /** What is known of the error's cause. */
  error_detail?: string | null;
  tool_count: number;
  tools?: string[];
  type?: string;
  url?: string;
  auth?: { kind?: string; authenticated?: boolean; client_id?: string };
  /** Why a new sign-in was not finished, while the present one stays in use. */
  sign_in_error?: string;
  /** The page to sign in on, while a connection waits for it. */
  sign_in_url?: string;
  /** The projects whose conversations may use it; empty for every one. */
  projects?: Array<{ id: string; name: string }>;
  command?: string[];
  cwd?: string;
  keep_running?: boolean;
  idle_limit_minutes?: number;
  call_limit_seconds?: number;
}

export interface McpService {
  name: string;
  title: string;
  description: { en: string };
  type: string;
  url: string;
  auth: Record<string, unknown>;
  /** The OAuth client the user registers with the service's maker. */
  client?: {
    maker: string;
    page: string;
    secret: 'required' | 'optional' | 'none';
    redirect_address: string;
    steps: Array<{ en: string }>;
  };
  token_page?: string;
  token_help?: { en: string };
}

/** What the user gives for a service: a token, a client of their own, or the one entered for `client_of`. */
export type Given = string | { client_id: string; client_secret: string } | { client_of: string };

export interface ServerRequest { path: string; method: string; body?: unknown }

export const serverPath = (name: string) => `/api/mcp/servers/${encodeURIComponent(name)}`;
/** Servers whose sign-in was cancelled in this terminal while a request waits for it. */
const cancelled = new Set<string>();
/** The Worker gives a sign-in four minutes. */
const CONNECT_MS = 360_000;

export const signInPage = (url: unknown): string | null => {
  if (typeof url !== 'string' || /[\p{Cc}\s]/u.test(url)) return null;
  try {
    const { protocol, username, password } = new URL(url);
    return (protocol === 'https:' || protocol === 'http:') && !username && !password ? url : null;
  } catch { return null; }
};

export const mcpState = (server: McpServer): string => {
  if (!server.enabled || server.error === 'disabled') return tr('disabled', '已停用');
  if (server.ready) return tr('ready', '已就绪');
  if (server.sign_in_url) return tr('waiting for a sign-in', '正在等待登录');
  if (server.standby) return tr('standby', '待命');
  return server.error ? tr(`error: ${server.error_detail || server.error}`, `错误：${server.error_detail || server.error}`) : tr('starting', '正在启动');
};

export const serverLine = (server: McpServer): string => {
  const mark = server.ready || server.standby ? '✓' : server.sign_in_url || (server.enabled && !server.error) ? '…' : '✗';
  const page = signInPage(server.sign_in_url);
  return tr(`${mark} ${server.name} — ${mcpState(server)} (${server.tool_count} tools)${page ? tr(`\n    sign in: ${page}`, `\n    登录：${page}`) : ''}`, `${mark} ${server.name} — ${mcpState(server)}（${server.tool_count} 个工具）${page ? tr(`\n    sign in: ${page}`, `\n    登录：${page}`) : ''}`);
};

/**
 * Carry out `request`, which connects the server `name`, and say how it ended.
 * While it waits the sign-in page is written once. Never rejects.
 */
export async function connectServer(
  name: string, request: ServerRequest, say: (text: string) => void, done: string, lookMs = 1000,
): Promise<void> {
  let isOver = false;
  let told: string | null = null;
  const look = async () => {
    while (!isOver) {
      await new Promise((resolve) => setTimeout(resolve, lookMs));
      if (isOver) return;
      const server = await workerJson<McpServer>(serverPath(name)).catch(() => null);
      const page = signInPage(server?.sign_in_url);
      if (isOver || !page || page === told) continue;
      told = page;
      say(tr(`Sign in to ${name} in your browser, on the computer OpenProgram runs on:\n${page}\nWith a browser on another computer: /mcp finish ${name}. /mcp cancel ${name} stops waiting.`, `请在运行 OpenProgram 的电脑上，用浏览器登录 ${name}：\n${page}\n浏览器在另一台电脑上时：/mcp finish ${name}。/mcp cancel ${name} 停止等待。`));
    }
  };
  void look();
  try {
    const status = await workerJson<McpServer>(request.path, { method: request.method, body: request.body, timeoutMs: CONNECT_MS });
    isOver = true;
    if (status.sign_in_error) say(tr(`MCP server ${name} keeps its present sign-in: ${plainText(status.sign_in_error)}`, `MCP 服务器 ${name} 保留现有登录：${plainText(status.sign_in_error)}`));
    else if (status.enabled === false || status.error === 'disabled') say(tr(`MCP server ${name} ${done}. It is switched off.`, `MCP 服务器 ${name} ${done}，目前已停用。`));
    else if (status.ready) say(tr(`MCP server ${name} ${done}: ready, ${status.tool_count} tools.`, `MCP 服务器 ${name} ${done}：已就绪，${status.tool_count} 个工具。`));
    else if (status.standby) say(tr(`MCP server ${name} ${done}: standby, ${status.tool_count} tools. The first call starts it.`, `MCP 服务器 ${name} ${done}：待命，${status.tool_count} 个工具。首次调用时启动。`));
    else say(tr(`MCP server ${name} did not connect: ${plainText(status.error_detail) || status.error || tr('no connection', '无连接')}`, `MCP 服务器 ${name} 未能连接：${plainText(status.error_detail) || status.error || tr('no connection', '无连接')}`));
  } catch (error) {
    isOver = true;
    // Cancelled here, which is said there.
    if (cancelled.has(name)) return;
    say(tr(`MCP server ${name} was not ${done}: ${errorText(error)}`, `MCP 服务器 ${name} 未能${done}：${errorText(error)}`));
  }
}

const sameAddress = (a?: string, b?: string) => (a ?? '').replace(/\/+$/, '') === (b ?? '').replace(/\/+$/, '');
export const serviceServer = (service: McpService, servers: McpServer[]): McpServer | undefined =>
  servers.find((server) => sameAddress(server.url, service.url));

/** Whether a token has to be typed first: none is stored, or the service refused it. */
export const needsToken = (service: McpService, server: McpServer | undefined): boolean =>
  !!service.token_page && (!server || /\bHTTP 40[13]\b/.test(server.error_detail ?? ''));

/** Whether the user's own client has to be entered first: none is stored, or it was refused. */
export const needsClient = (service: McpService, server: McpServer | undefined): boolean =>
  !!service.client && (!server?.auth?.client_id || concernsClient(server.error_detail));

/** The name a new server of the service gets: its own, or with a number when another server has that. */
export function freeName(service: McpService, servers: McpServer[]): string {
  const taken = new Set(servers.map((server) => server.name));
  let name = service.name;
  for (let number = 2; taken.has(name); number += 1) name = `${service.name}-${number}`;
  return name;
}

/** The request that connects a service: a new server, or the one that is there again. */
export function serviceRequest(service: McpService, server: McpServer | undefined, given?: Given, name = service.name): ServerRequest {
  const auth = typeof given === 'string' ? { kind: 'bearer', token: given } : { ...service.auth, ...given };
  if (!server) {
    const { type, url } = service;
    return { path: '/api/mcp/servers', method: 'POST', body: { name, type, url, auth } };
  }
  const path = serverPath(server.name);
  if (given) return { path, method: 'PATCH', body: { enabled: true, auth } };
  if (!server.enabled) return { path: `${path}/enable`, method: 'POST' };
  if (server.error_kind === 'needs_reauth') return { path: `${path}/auth/reauth`, method: 'POST' };
  return { path: `${path}/restart`, method: 'POST' };
}

export async function connectService(
  service: McpService, server: McpServer | undefined, given: Given | undefined, say: (text: string) => void, name = service.name,
): Promise<void> {
  await connectServer(server?.name ?? name, serviceRequest(service, server, given, name), say, 'connected');
}

/** Sign in to a server anew, also with another account. The present sign-in stays in use until the new one is finished. */
export async function signInAgain(name: string, say: (text: string) => void): Promise<void> {
  try {
    const { auth } = await workerJson<McpServer>(serverPath(name));
    if (auth?.kind !== 'oauth') { say(tr(`MCP server ${name} has no sign-in in the browser.`, `MCP 服务器 ${name} 不使用浏览器登录。`)); return; }
  } catch (error) {
    say(tr(`MCP server ${name}: ${errorText(error)}`, `MCP 服务器 ${name}：${errorText(error)}`));
    return;
  }
  await connectServer(name, { path: `${serverPath(name)}/auth/reauth`, method: 'POST' }, say, tr('signed in', '已登录'));
}

/** One server for /mcp show: how it is reached, for whom, when it runs, its tools. */
export function serverText(server: McpServer): string {
  const page = signInPage(server.sign_in_url);
  const rows: Array<[string, string | undefined]> = [
    [tr('state', '状态'), mcpState(server)], [tr('sign in', '登录'), page ?? undefined],
    [tr('address', '地址'), server.url || undefined], [tr('command', '命令'), server.command?.join(' ') || undefined], [tr('folder', '文件夹'), server.cwd || undefined],
    [tr('projects', '项目'), server.projects?.map((project) => project.name || project.id).join(', ') || undefined],
    [tr('runs', '运行方式'), server.url || server.keep_running === undefined ? undefined
      : server.keep_running ? tr('always', '始终运行') : tr(`when used; stopped after ${server.idle_limit_minutes} minutes without use`, `按需运行；${server.idle_limit_minutes} 分钟未使用后停止`)],
    [tr('tool timeout', '工具超时'), server.call_limit_seconds ? `${server.call_limit_seconds} s` : undefined],
    [tr('tools', '工具'), (server.tools ?? []).join(', ') || tr('none', '无')],
  ];
  return [tr(`MCP server: ${server.name}`, `MCP 服务器：${server.name}`), ...rows.flatMap(([label, value]) => (value ? [`${label}: ${value}`] : []))].join('\n');
}

/** Stop waiting for a connection. The Worker removes a server that was only added for it. */
export async function cancelSignIn(name: string, say: (text: string) => void): Promise<void> {
  cancelled.add(name);
  try {
    const { removed } = await workerJson<{ removed?: string }>(`${serverPath(name)}/auth/cancel`, { method: 'POST' });
    say(removed ? tr(`Stopped waiting for ${name}, which is removed again.`, `已停止等待 ${name}，并已将其移除。`) : tr(`Stopped waiting for ${name}. /mcp shows its state.`, `已停止等待 ${name}。/mcp 可查看其状态。`));
  } catch (error) {
    say(tr(`Still waiting for ${name}: ${errorText(error)}`, `仍在等待 ${name}：${errorText(error)}`));
  } finally {
    // The waiting request is answered as well by now, unless none waited.
    setTimeout(() => cancelled.delete(name), 5000).unref?.();
  }
}

export const readServers = (signal?: AbortSignal) =>
  workerJson<{ servers?: McpServer[] }>('/api/mcp/servers', { signal }).then(({ servers }) => servers ?? []);
export const readServices = (signal?: AbortSignal) =>
  workerJson<{ connectors?: McpService[] }>('/api/mcp/catalog/suggested', { signal }).then(({ connectors }) => connectors ?? []);
