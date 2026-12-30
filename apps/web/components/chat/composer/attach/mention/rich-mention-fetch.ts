/**
 * On-demand HTTP fetchers for rich `@` mention categories (`@symbol:`, `@git:`, `@agent:`).
 * Dynamically imported by `use-file-mention.ts` only once the user enters a rich
 * category prefix, keeping the initial shell bundle slim.
 */
import { mentionScopeParams, type MentionScope } from "./at-mention";
import type { FileMatch, MentionNote } from "./file-menu";
import type { AgentMention, GitMention, SymbolMention } from "./mention-sources";

export interface RichMentionFetchResult {
  matches: FileMatch[];
  note: MentionNote | null;
}

export async function fetchRichMentions(
  mode: "symbol" | "git" | "agent",
  query: string,
  scope: MentionScope | null | undefined,
  limit: number,
): Promise<RichMentionFetchResult> {
  if (mode === "symbol") {
    const q = mentionScopeParams(scope, new URLSearchParams({ q: query, limit: String(limit) }));
    const r = await fetch(`/api/symbol-search?${q.toString()}`);
    if (!r.ok) throw new Error(`HTTP ${r.status}`);
    const data = (await r.json()) as {
      symbols?: Array<{
        name: string;
        qualname?: string;
        kind: string;
        file: string;
        line: number;
        end_line?: number;
        signature?: string;
      }>;
      warm?: boolean;
      warming?: boolean;
    };
    const matches = (data.symbols || []).map<SymbolMention>((sym) => ({
      kind: "symbol",
      name: sym.name,
      qualname: sym.qualname || sym.name,
      symbolKind: sym.kind || "symbol",
      file: sym.file,
      line: sym.line,
      end_line: sym.end_line ?? sym.line,
      signature: sym.signature || "",
    }));
    const note: MentionNote | null = !data.warm && data.warming && matches.length === 0 ? "warming" : null;
    return { matches, note };
  }
  if (mode === "git") {
    const q = mentionScopeParams(scope, new URLSearchParams({ q: query, limit: String(limit) }));
    const r = await fetch(`/api/git-mentions?${q.toString()}`);
    if (!r.ok) throw new Error(`HTTP ${r.status}`);
    const data = (await r.json()) as {
      is_git?: boolean;
      items?: Array<{
        ref: string;
        token: string;
        label: string;
        description?: string;
        git_kind?: "diff" | "staged" | "log" | "ref";
      }>;
    };
    const matches = (data.items || []).map<GitMention>((item) => ({
      kind: "git",
      ref: item.ref,
      token: item.token,
      label: item.label,
      description: item.description || "",
      gitKind: item.git_kind || "ref",
    }));
    return { matches, note: data.is_git === false ? "not_git" : null };
  }
  const q = new URLSearchParams({ q: query, limit: String(limit) });
  const r = await fetch(`/api/agent-mentions?${q.toString()}`);
  if (!r.ok) throw new Error(`HTTP ${r.status}`);
  const data = (await r.json()) as {
    agents?: Array<{
      id: string;
      name: string;
      description?: string;
      builtin?: boolean;
      read_only?: boolean;
      source?: "builtin" | "user" | "markdown";
    }>;
  };
  const matches = (data.agents || []).map<AgentMention>((agent) => ({
    kind: "agent",
    id: agent.id,
    name: agent.name,
    description: agent.description || "",
    builtin: Boolean(agent.builtin),
    readOnly: Boolean(agent.read_only),
    source: agent.source || "user",
  }));
  return { matches, note: null };
}
