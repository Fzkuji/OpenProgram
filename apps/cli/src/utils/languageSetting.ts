/**
 * Writes the setting `interface.language`, which this interface shares with
 * the command line and the chat channels. It holds here at once; the Worker
 * keeps it for the next starts.
 */
import { languageName, setLanguage, tr, type LanguageSetting } from '../i18n.js';
import { backendBase, backendFetch } from './backend.js';
import { readCliConfig, writeCliConfig } from './cliConfig.js';

export async function chooseLanguage(next: LanguageSetting, say: (text: string) => void): Promise<void> {
  setLanguage(next);
  say(tr(`Language of the terminal interface and the command line: ${languageName(next)}.`, `终端界面和命令行的语言：${languageName(next)}。`));
  let reason = '';
  try {
    const answer = await backendFetch(`${backendBase()}/api/settings`, {
      method: 'POST', headers: { 'Content-Type': 'application/json' }, body: JSON.stringify({ key: 'interface.language', value: next }),
    });
    if (!answer.ok) reason = String((await answer.json().catch(() => ({})) as { error?: unknown }).error ?? `HTTP ${answer.status}`);
  } catch (error) {
    reason = error instanceof Error ? error.message : String(error);
  }
  if (reason) {
    say(tr(`It could not be saved and holds until this interface is closed: ${reason}`, `未能保存，只在关闭此界面之前有效：${reason}`));
  } else if (readCliConfig().language) {
    writeCliConfig({ language: undefined });
  }
}
