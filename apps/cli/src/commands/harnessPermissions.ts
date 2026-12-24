/** What the Ask mode means in an agent the general ACP engine runs: each decides by its own
 *  settings which tools it asks about (the web's texts are in use-permission-mode.ts). */
const ASKS: Record<string, string> = {
  grok: "asks about what Grok Build's permission rules do not allow",
  opencode: "asks where OpenCode's permission setting says ask; by default it runs most tools",
  pi: 'Pi runs its own tools without asking; only its extensions ask',
  goose: "asks where Goose's mode requires approval; in its auto mode it asks nothing",
  copilot: 'asks before tools Copilot CLI has not been allowed to use',
};

export function askMeaning(harness: string | undefined): string | undefined {
  if (!harness) return undefined;
  return ASKS[harness] ?? (harness.startsWith('acp-')
    ? 'asks when the agent requests approval; its own settings decide about what' : undefined);
}
