/**
 * What the Worker says of an MCP connection, in both languages. The reasons
 * are its own fixed sentences (openprogram/extensions/mcp/token_storage.py,
 * oauth_flow.py); anything else, such as "HTTP 503 Service Unavailable", is
 * shown as it is.
 */
type Text = (en: string, zh: string) => string;

const REASONS_ZH: Record<string, string> = {
  "the sign-in was not finished in time": "未在时限内完成登录",
  "the sign-in was refused": "登录被拒绝",
  "a sign-in in the browser is needed": "需要在浏览器中登录",
  "the local port for the sign-in's answer is in use": "接收登录结果的本机端口已被占用",
  "the client ID or client secret was not accepted": "客户端 ID 或客户端密钥未被接受",
  "the redirect address is not the one registered with the client": "重定向地址与客户端登记的不一致",
  "the server registers no clients by itself: enter a client ID registered with its maker":
    "服务器不提供自动注册：请填写在其服务商处注册的客户端 ID",
  "that server has no client for this service": "那个服务器没有可用于这个服务的客户端",
  "enter the whole address: its hidden parts are not kept when it changes": "请填写完整地址：地址更改后，其中隐藏的部分不会保留",
  "MCP config changed concurrently; retry the request": "MCP 配置刚刚被其他操作更改，请重试",
  "this address does not hold the answer of a sign-in": "这个地址不含登录结果",
  "this address belongs to another sign-in": "这个地址属于另一次登录",
  "this sign-in has already ended": "这次登录已经结束",
};

/** Reasons that name something, and the answers of the MCP routes (routes/catalog/mcp.py) to a connection. */
const PATTERNS_ZH: [RegExp, (...named: string[]) => string][] = [
  [/^the sign-in was not accepted \((.+)\)$/, (code) => `登录未被接受（${code}）`],
  [/^the sign-in cannot be renewed now: (.+)$/, (why) => `现在无法续期登录：${why}`],
  [/^server '(.+)' already exists$/, (name) => `已有名为 ${name} 的服务器`],
  [/^server '(.+)' was (?:changed or )?removed while it connected$/, (name) => `连接过程中，服务器 ${name} 被更改或移除`],
  [/^the sign-in to '(.+)' was cancelled$/, (name) => `已取消登录 ${name}`],
  [/^stored credentials are not sent to another host; enter them again: (.+)$/, (names) => `已保存的凭据不会发送到其他主机，请重新填写：${names}`],
];

export function reasonText(text: Text, reason: string): string {
  for (const [pattern, zh] of PATTERNS_ZH) {
    const found = pattern.exec(reason);
    if (found) return text(reason, zh(...found.slice(1)));
  }
  return text(reason, REASONS_ZH[reason] ?? reason);
}

/** Whether a failure speaks of the client the user registers, not of the sign-in: trying again changes nothing. */
export const concernsClient = (reason?: string | null) =>
  /client ID|redirect address/.test(reason || "");

/** Enabled, not connected and not failed: a connection is being made. */
export const isConnecting = (server: { enabled: boolean; ready: boolean; standby?: boolean; error: string | null }) =>
  server.enabled && !server.ready && !server.standby && !server.error;
