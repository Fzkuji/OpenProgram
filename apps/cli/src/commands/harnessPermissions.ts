/** What the Ask mode means in an agent the general ACP engine runs: each decides by its own
 *  settings which tools it asks about (the web's texts are in use-permission-mode.ts). */
import { tr } from '../i18n.js';

const ASKS: Record<string, string> = {
  get grok() { return tr("asks about what Grok Build's permission rules do not allow", '对 Grok Build 权限规则不允许的操作进行询问'); },
  get opencode() { return tr("asks where OpenCode's permission setting says ask; by default it runs most tools", '在 OpenCode 的权限设置为 ask 时询问；默认直接运行大多数工具'); },
  get pi() { return tr('Pi runs its own tools without asking; only its extensions ask', 'Pi 运行自己的工具时不询问，只有它的扩展会询问'); },
  get goose() { return tr("asks where Goose's mode requires approval; in its auto mode it asks nothing", '在 Goose 的模式要求审批时询问；auto 模式下不询问'); },
  get copilot() { return tr('asks before tools Copilot CLI has not been allowed to use', '对 Copilot CLI 未获准使用的工具进行询问'); },
};

export function askMeaning(harness: string | undefined): string | undefined {
  if (!harness) return undefined;
  return ASKS[harness] ?? (harness.startsWith('acp-')
    ? tr('asks when the agent requests approval; its own settings decide about what', '在 Agent 请求审批时询问；请求哪些操作由它自己的设置决定') : undefined);
}
