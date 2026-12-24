/**
 * Why an outside agent (Claude Code, Codex, an ACP agent …) could not run a
 * turn, in the interface language. The Worker words these failures in English
 * (openprogram/runtime/harnesses: machine.py, execution.py and the engines);
 * the details under the headline keep its own text, with the command to run.
 */
type Text = (en: string, zh: string) => string;

/** "[error] LLMError: " before a failure stored as a reply's text, and "Codex: " before one that names its agent. */
const WRAPPED = /^\[error\] LLMError: /;

type Rule = [pattern: RegExp, say: (found: RegExpExecArray, text: Text) => string];

const RULES: Rule[] = [
  [/^(?:[^:\n]{1,40} did not start: )?([^:\n]{1,60}) is not installed on (this computer|[^\n]{1,80}?)[.:]/, ([, agent, where], text) =>
    where === "this computer"
      ? text(`${agent} is not installed on this computer. Install it, or choose another agent in the Harness menu.`,
        `这台电脑上没有安装 ${agent}。请安装它，或在 Harness 菜单里选择其他 Agent。`)
      : text(`${agent} is not installed on ${where}. Install it there, or choose another agent in the Harness menu.`,
        `${where} 上没有安装 ${agent}。请在那里安装，或在 Harness 菜单里选择其他 Agent。`)],
  [/^`([^`\n]{1,80})` was not found on this computer/, ([, command], text) =>
    text(`The agent's command ${command} was not found on this computer.`, `这台电脑上找不到这个 Agent 的命令 ${command}。`)],
  [/^(?:This agent|The agent this conversation runs in) was removed from OpenProgram/, (_found, text) =>
    text("This conversation's agent was removed from OpenProgram. Choose another one in the Harness menu.",
      "这个对话的 Agent 已从 OpenProgram 移除。请在 Harness 菜单里选择其他 Agent。")],
  [/^([^:\n]{1,60}) runs on this computer only, and this conversation's folder is on ([^\n]{1,80}?)\.(?:\s|$)/, ([, agent, where], text) =>
    text(`${agent} runs on this computer only, and this conversation's folder is on ${where}. Choose another agent in the Harness menu.`,
      `${agent} 只能在这台电脑上运行，而这个对话的文件夹在 ${where} 上。请在 Harness 菜单里选择其他 Agent。`)],
  [/^Third-party agents run on this computer, on SSH hosts and in WSL distributions, not on ([^\n]{1,80}?)\. Choose/, ([, where], text) =>
    text(`Third-party agents do not run on ${where}. Choose OpenProgram in the Harness menu.`,
      `第三方 Agent 不能在 ${where} 上运行。请在 Harness 菜单里选择 OpenProgram。`)],
  [/ is on machine '([^'\n]+)', which no longer exists/, ([, where], text) =>
    text(`This conversation's folder is on the machine ${where}, which was removed. Add it again in Settings → Devices.`,
      `这个对话的文件夹在机器 ${where} 上，但该机器已被移除。请在“设置 → 设备”中重新添加。`)],
  [/ is on machine '([^'\n]+)', but /, ([, where], text) =>
    text(`This conversation's folder is on the machine ${where}, which cannot be used now. Check it in Settings → Devices.`,
      `这个对话的文件夹在机器 ${where} 上，但它现在不能使用。请在“设置 → 设备”中检查。`)],
  [/^\S{1,60} cannot enforce the host sandbox\./, (_found, text) =>
    text("This agent does not run while OpenProgram's Sandbox is on. Turn Sandbox off for this conversation, or choose OpenProgram in the Harness menu.",
      "OpenProgram 的沙箱开启时，这个 Agent 不能运行。请为这个对话关闭沙箱，或在 Harness 菜单里选择 OpenProgram。")],
  [/^\S{1,60} cannot enforce host (?:deny|ask) rules for all tool calls\./, (_found, text) =>
    text("This agent does not run while OpenProgram's permission rules forbid or ask about tools, because it cannot apply them. Choose OpenProgram in the Harness menu.",
      "OpenProgram 的权限规则里有禁止或询问的工具时，这个 Agent 不能运行，因为它无法执行这些规则。请在 Harness 菜单里选择 OpenProgram。")],
  [/^([^:\n]{1,40}) did not start(?: a (?:thread|session|conversation|chat))?(?::|\.?$)/, ([, agent], text) =>
    text(`${agent} did not start. The details say why.`, `${agent} 没有启动，原因见错误详情。`)],
  [/^([^:\n]{1,40}) stopped(?: unexpectedly)?\.?$/, ([, agent], text) =>
    text(`${agent} ended before the reply was finished. Send the message again.`, `${agent} 在回复完成前退出了。请重新发送消息。`)],
];

/** The headline of such a failure; null for any other. A reply's text counts only as the stored failure itself. */
export function agentFailure(errorDetail: string | undefined, content: string, text: Text): string | null {
  const said = (errorDetail || (WRAPPED.test(content) ? content : "")).trim();
  if (!said) return null;
  const whole = said.replace(WRAPPED, "");
  // An engine names its agent before what the agent's program said.
  for (const line of [whole, whole.replace(/^[^:\n]{1,40}: /, "")]) {
    for (const [pattern, say] of RULES) {
      const found = pattern.exec(line);
      if (found) return say(found, text);
    }
  }
  return null;
}
