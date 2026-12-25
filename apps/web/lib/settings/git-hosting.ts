/** The GitLab servers of the App and the sign-in at each (openprogram/operations/git_hosting.py).
 *  No reply holds a token. */
import type { Refusal } from "../git/github-problems.ts";
import { HttpError, jsonFetch } from "../net/fetch-client.ts";

export const GIT_HOSTING_URL = "/api/git-hosting";

export interface GitLabServerRow {
  address: string;
  host: string;
  /** Other host names SSH remotes use for it. */
  ssh_hosts: string[];
  /** Added by the person; gitlab.com and servers only `glab` knows are not. */
  own: boolean;
  certificate: { subject: string; expires: number | null } | null;
  account: {
    user: string; scopes: string[] | null; expires_at: string | null; added_at: number;
    /** Null where the server does not say what the token may do. */
    can_write: boolean | null;
  } | null;
  /** The GitLab CLI is signed in to it. */
  glab: boolean;
  token_page: string;
}
export interface GitHosting { servers: GitLabServerRow[]; glab_installed: boolean }
export interface GitLabCheck { sign_in: "token" | "glab" | ""; user: string; can_write?: boolean | null }

type Change = "add" | "remove" | "sign-in" | "sign-out";

/** One change; what refused it is the answer, not an exception. */
export async function changeGitHosting(
  change: Change, body: Record<string, unknown>,
): Promise<{ view: GitHosting; refusal: null } | { view: null; refusal: Refusal }> {
  try {
    return { view: await jsonFetch<GitHosting>(`${GIT_HOSTING_URL}/${change}`, { method: "POST", body: JSON.stringify(body) }), refusal: null };
  } catch (error) {
    return { view: null, refusal: refusalOf(error) };
  }
}

export async function checkGitLab(address: string): Promise<{ found: GitLabCheck; refusal: null } | { found: null; refusal: Refusal }> {
  try {
    const { check } = await jsonFetch<{ check: GitLabCheck }>(`${GIT_HOSTING_URL}/check`, { method: "POST", body: JSON.stringify({ address }) });
    return { found: check, refusal: null };
  } catch (error) {
    return { found: null, refusal: refusalOf(error) };
  }
}

/** What the worker refused, with the host and the code the words are chosen by. */
export function refusalOf(error: unknown): Refusal {
  if (error instanceof HttpError && error.body) {
    try {
      const said = JSON.parse(error.body) as Partial<Refusal>;
      if (typeof said.error === "string") return { ...said, error: said.error };
    } catch { /* not the worker's own answer */ }
  }
  return { error: error instanceof Error ? error.message : String(error) };
}
