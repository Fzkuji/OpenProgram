/** What the backend (websocket_actions/context_commits.py) sends of the
 *  requests the model was sent: the row of one, and what it held. Kept in one
 *  file so every subcomponent imports the same source of truth. */

export type StateName = "full" | "aged" | "cleared" | "summary";

/** One request: the round of a reply it was sent for. */
export interface CommitMeta {
  id: string;
  created_at: number;
  head_node_id: string;
  /** Requests sharing the same turn_group_id lie behind the same fork of
   *  the conversation and collapse into one row with a switcher. */
  turn_group_id: string;
  model: string;
  round: number;
  rounds: number;
}

export interface CommitItem {
  source_node_id: string;
  role: string;
  /** How the model read it then; a state this page does not know is shown by its name. */
  state: StateName | (string & {});
  rendered: string;
  tokens: number;
}

export interface CommitDetail {
  id: string;
  session_id?: string;
  items: CommitItem[];
  error?: string | null;
}

/** Background tint + foreground colour per item state. "full" is
 *  rendered muted so non-trivial states (aged / cleared / summary)
 *  visually pop without being garish. */
export const STATE_COLOR: Record<StateName, { bg: string; fg: string }> = {
  full:       { bg: "var(--commit-state-full-bg)", fg: "var(--text-muted)" },
  aged:       { bg: "var(--commit-state-aged-bg)", fg: "var(--commit-state-aged)" },
  cleared:    { bg: "var(--commit-state-cleared-bg)", fg: "var(--commit-state-cleared)" },
  summary:    { bg: "var(--commit-state-summary-bg)", fg: "var(--commit-state-summary)" },
};
