/** The tool an approval is about, and whether its command asks to leave the sandbox. */
export function askedTool(tool = ""): { tool: string; outsideSandbox: boolean } {
  const suffix = ":sandbox-escalation";
  const outsideSandbox = tool.endsWith(suffix);
  return { tool: outsideSandbox ? tool.slice(0, -suffix.length) : tool, outsideSandbox };
}

/** Tools whose approval shows a command line. */
export const COMMAND_TOOLS = ["bash", "shell", "exec_command"];
