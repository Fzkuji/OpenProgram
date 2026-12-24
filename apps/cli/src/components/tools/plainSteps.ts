/**
 * The steps of a reply in the ordinary words of the simple view: the same
 * sentence as the Web transcript's (tool-group-summary.ts with `plain`),
 * built from the terminal's tool calls.
 */
import { summarizeToolGroup } from '../../../../web/components/chat/messages/execution/tool-group-summary.ts';
import type { AssistantBlock } from '../../../../web/lib/chat/transcript/model/rows.ts';
import type { ToolCall } from '../Turn.js';
import { toolKind } from './toolView.js';
import { tr } from '../../i18n.js';

/** Other agents' spellings (`Bash`, `MultiEdit`, `LS`), as OpenProgram names the tool. */
function ownName(tool: string): string {
  const kind = toolKind(tool);
  if (kind === 'bash' || kind === 'read' || kind === 'edit' || kind === 'write' || kind === 'list') return kind;
  if (kind === 'search') return tool.toLowerCase() === 'glob' ? 'glob' : 'grep';
  return tool;
}

const block = (call: ToolCall): AssistantBlock => ({
  type: 'tool',
  tool: ownName(call.tool),
  input: call.input,
  tool_call_id: call.id,
  result: call.result,
  is_error: call.status === 'error',
});

export function plainSteps(calls: ToolCall[]): { sentence: string; failed: number; running: boolean } {
  const running = calls.filter((call) => call.status === 'running').map((call) => call.id);
  const { label, failed } = summarizeToolGroup(calls.map(block), {
    text: tr,
    plain: true,
    active: running.length > 0,
    runningIds: new Set(running),
  });
  return { sentence: label, failed, running: running.length > 0 };
}
