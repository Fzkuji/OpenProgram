/** The ACP agents the person added (`/api/harnesses/acp-agents`, runtime/harnesses/acp/agents.py). */

export const ACP_AGENTS_KEY = ["acp-agents"] as const;
export const ACP_AGENTS_URL = "/api/harnesses/acp-agents";

export interface AddedAgent {
  id: string;
  name: string;
  command: string[];
  /** The command as it is typed into the form. */
  command_text: string;
  /** The names of its environment variables; their values are never sent. */
  env: string[];
  /** Those of them whose value is not on this computer. */
  missing_env: string[];
  installed: boolean;
}

/** One environment variable in the form. */
export interface Variable {
  key: number;
  name: string;
  value: string;
  /** It has a value on the server that this page does not see. */
  kept: boolean;
}

/** The variables of an agent as the form begins with them. */
export function variablesOf(agent: AddedAgent | undefined): Variable[] {
  return (agent?.env ?? []).map((name, key) => ({ key, name, value: "", kept: !agent!.missing_env.includes(name) }));
}

/** What the form sends: a kept value left alone is `null`. A row with neither name nor value is
 *  nothing; `wrong` names a row that cannot be sent. */
export function sentVariables(rows: Variable[], before: string[] = []): {
  env: Record<string, string | null>;
  wrong?: { name: string; why: "name" | "value" | "twice" };
} {
  const env: Record<string, string | null> = {};
  for (const row of rows) {
    const name = row.name.trim();
    if (!name && !row.value) continue;
    if (!/^[A-Za-z_][A-Za-z0-9_()]*$/.test(name)) return { env, wrong: { name: name || row.value.slice(0, 3) + "…", why: "name" } };
    if (name in env) return { env, wrong: { name, why: "twice" } };
    const kept = row.kept && !row.value && before.includes(name);
    if (!row.value && !kept) return { env, wrong: { name, why: "value" } };
    env[name] = kept ? null : row.value;
  }
  return { env };
}
