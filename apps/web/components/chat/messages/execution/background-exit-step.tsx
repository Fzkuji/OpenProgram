"use client";

/**
 * The first step of a reply a background command's end started: that end,
 * drawn as a function call and its result, folded under the same header as
 * any other run of calls. Several that ended meanwhile fold under one header. The notice that started the turn is the runtime
 * talking to the agent, so it is never drawn as a message of its own.
 */
import { selectRow, useSessionStore, type AssistantBlock, type ChatMsg } from "@/lib/session-store";
import { useTranslation } from "@/lib/i18n";
import { readBackgroundExits, type BackgroundExit } from "@/lib/chat/transcript/background-exit";

import { ExecutionStrip, FunctionStep } from "./execution-strip";

export function BackgroundExitStep({ reply, viewKey, sessionId }: {
  reply: ChatMsg;
  viewKey?: string;
  sessionId?: string;
}) {
  // The notice the reply answers: the server names it as the reply's predecessor.
  const prompt = useSessionStore(selectRow(viewKey, reply.calledBy));
  const { text } = useTranslation();
  if (prompt?.role !== "user" || prompt.source !== "process_exit") return null;
  const exits = readBackgroundExits(prompt.content || "");
  if (!exits.length) return null;
  const command = exits[0].command.split("\n")[0];
  const block = (exit: BackgroundExit, id: string): AssistantBlock => {
    const status = exit.exitCode === null
      ? text("Failed in its supervisor", "在监管进程中失败")
      : text(`Exited with code ${exit.exitCode}`, `退出码 ${exit.exitCode}`);
    const took = exit.seconds === null ? "" : text(` after ${exit.seconds} s`, `，用时 ${exit.seconds} 秒`);
    return {
      type: "tool",
      tool: "background_exit",
      tool_call_id: id,
      input: JSON.stringify({ command: exit.command }),
      result: status + took + (exit.output.trim() ? `\n\n${exit.output}` : ""),
      state: exit.failed ? "failed" : "done",
    };
  };
  return (
    <ExecutionStrip
      expansionId={`${prompt.id}:exit`}
      label={{
        label: exits.length > 1
          ? text(`${exits.length} background commands ended`, `${exits.length} 条后台命令已结束`)
          : text(`Background command ended: ${command}`, `后台命令已结束：${command}`),
        failed: exits.filter((exit) => exit.failed).length,
        added: null,
        removed: null,
      }}
    >
      {exits.map((exit, index) => {
        const id = index ? `${prompt.id}:exit:${index}` : `${prompt.id}:exit`;
        return <FunctionStep key={id} block={block(exit, id)} sessionId={sessionId} expansionId={`${id}:step`} />;
      })}
    </ExecutionStrip>
  );
}
