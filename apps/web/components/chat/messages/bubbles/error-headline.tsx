"use client";

/** Why a turn failed, in one line with what to do about it. Loaded apart from
 *  the replies, since few of them fail. */
import { agentFailure } from "@/lib/chat/transcript/agent-failure";
import { toolSchemaError, toolSchemaErrorCopy } from "@/lib/chat/transcript/tool-schema-error";
import { useTranslation } from "@/lib/i18n";
import { autoRefusal } from "@/lib/models/auto-model";
import type { ChatMsg } from "@/lib/session-store/types";

export function ErrorHeadline({ msg, rewindOffered }: { msg: ChatMsg; rewindOffered: boolean }) {
  const { text } = useTranslation();
  return errorHeadline(msg, text, rewindOffered) || text("This reply could not be completed.", "本次回复未能完成。");
}

/** An outside agent's refused sign-in (its error names it first): its own
 *  sign-in is what to fix, not a key in Model Services. */
function harnessSignIn(msg: ChatMsg, text: (en: string, zh: string) => string): string | null {
  // The failure reads "Claude Code: …", or "[error] LLMError: Claude Code: …" as a reply's text.
  const said = msg.errorDetail || msg.content || "";
  const agent = /^(?:\[error\] LLMError: )?(Claude Code|Codex|DeepSeek Harness|Gemini CLI)\b/.exec(said)?.[1];
  if (agent === "Claude Code" && /invalid api key/i.test(said)) {
    // It was handed the Model Services key, and that key was refused.
    return text(
      "Claude Code's Anthropic API key was rejected — check it in Settings → Model Services, or run `claude auth login` in a terminal.",
      "Claude Code 用的 Anthropic API 密钥被拒 —— 去 设置 → LLM 服务商 检查，或在终端运行 `claude auth login`。",
    );
  }
  if (agent === "Claude Code") {
    return text(
      "Claude Code isn't signed in — run `claude auth login` in a terminal, or add an Anthropic API key in Settings → Model Services.",
      "Claude Code 还没登录 —— 在终端运行 `claude auth login`，或在 设置 → LLM 服务商 添加 Anthropic API 密钥。",
    );
  }
  if (agent === "Codex") {
    return text("Codex isn't signed in — run `codex login` in a terminal.", "Codex 还没登录 —— 在终端运行 `codex login`。");
  }
  if (agent === "Gemini CLI" && /api key not valid|invalid api key/i.test(said)) {
    // It was handed a Gemini API key (its own or the Model Services one), and that key was refused.
    return text(
      "Gemini CLI's Gemini API key was rejected — check it in Settings → Model Services, or run `gemini` in a terminal and sign in with Google.",
      "Gemini CLI 用的 Gemini API 密钥被拒 —— 去 设置 → LLM 服务商 检查，或在终端运行 `gemini` 用 Google 账号登录。",
    );
  }
  if (agent === "Gemini CLI") {
    return text(
      "Gemini CLI isn't signed in — run `gemini` in a terminal and sign in with Google, or add a Google API key in Settings → Model Services.",
      "Gemini CLI 还没登录 —— 在终端运行 `gemini` 用 Google 账号登录，或在 设置 → LLM 服务商 添加 Google API 密钥。",
    );
  }
  if (agent === "DeepSeek Harness") {
    return text("DeepSeek Harness isn't signed in — sign in in its app.", "DeepSeek Harness 还没登录 —— 在它的 App 里登录。");
  }
  // An agent the general ACP engine runs names its own sign-in (runtime/harnesses/acp/client.py).
  const acp = /^(?:\[error\] LLMError: )?([^:\n]+): not signed in\. (.+?), then send the message again/.exec(said);
  if (acp) {
    const commands = [...acp[2].matchAll(/`[^`]+`/g)].map(([command]) => command);
    const zh = commands.length
      ? `在终端运行 ${commands[0]}${commands[1] ? `，然后输入 ${commands[1]}` : ""}`
      : "用它自己的命令登录";
    return text(`${acp[1]} isn't signed in. ${acp[2]}, then send the message again.`, `${acp[1]} 还没登录 —— ${zh}，然后重新发送消息。`);
  }
  return null;
}

/** Categorized, actionable headline for a failed turn, by error reason
 *  (see docs/design/providers/reliability/error-taxonomy-propagation.md). Returns null
 *  for reasons with no copy better than the raw message. */
export function errorHeadline(
  msg: ChatMsg,
  text: (en: string, zh: string) => string,
  rewindOffered: boolean,
): string | null {
  const said = msg.errorDetail || msg.content || "";
  if (said.includes("The disk is full, so the reply stopped here")) {
    return text("The disk is full, so the reply stopped here. What it had done is saved. Free some space, then ask it to go on.",
      "磁盘已满，回复在此停止，已完成的部分已保存。请先释放空间，然后让它继续。");
  }
  if (said.includes("The disk is full, so the reply could not go on")) {
    return text("The disk is full, so the reply could not go on and its last part may not be saved. Free some space, then ask it to go on.",
      "磁盘已满，回复无法继续，最后一部分可能没有保存。请先释放空间，然后让它继续。");
  }
  const schemaError = toolSchemaError(msg.errorDetail, msg.content);
  if (schemaError) return toolSchemaErrorCopy(schemaError, text);
  const after = msg.errorRetryAfterS ? Math.ceil(msg.errorRetryAfterS) : 0;
  switch (msg.errorReason) {
    case "rate_limit":
      return after
        ? text(`Rate limited — try again in ${after}s.`, `请求过于频繁 —— ${after} 秒后重试。`)
        : text("Rate limited — try again shortly.", "请求过于频繁 —— 稍后重试。");
    case "auth":
      return harnessSignIn(msg, text) ?? text(
        "Your API key was rejected — check it in Settings → Model Services.",
        "API 密钥被拒 —— 去 设置 → LLM 服务商 检查。",
      );
    case "authz":
      return text(
        "Not authorized — check your plan / access for this model.",
        "无权限 —— 检查该模型的套餐 / 访问权限。",
      );
    case "blocked":
      return text(
        "The provider's network refused the address you connect from — switch your proxy node or turn off the VPN, then try again.",
        "模型服务的网络拒绝了你当前的出口地址 —— 换一个代理节点或关闭 VPN 后重试。",
      );
    case "context":
      return rewindOffered
        ? text(
          "This conversation is too long — rewind to an earlier message, compact it or start a new chat.",
          "对话太长 —— 回退到更早的消息、压缩或新开对话。",
        )
        : text(
          "This conversation is too long — compact it or start a new chat.",
          "对话太长 —— 压缩或新开对话。",
        );
    case "policy":
      return rewindOffered
        ? text(
          "The provider blocked this request (content policy). Rewind to change the message.",
          "提供商按内容政策拦截了此请求，可以回退后修改这条消息。",
        )
        : text(
          "The provider blocked this request (content policy).",
          "提供商按内容政策拦截了此请求。",
        );
    case "provider":
    case "transport":
      return agentFailure(msg.errorDetail, msg.content || "", text) ?? text(
        "Temporary provider / network error — try again.",
        "提供商 / 网络临时错误 —— 重试即可。",
      );
    case "timeout":
      return text("The request timed out — try again.", "请求超时 —— 重试。");
    default:
      // invalid / unknown → the raw message only, unless Auto had no model to
      // choose or an outside agent could not run
      return autoRefusal(msg.errorDetail || msg.content || "", text) ?? agentFailure(msg.errorDetail, msg.content || "", text);
  }
}
