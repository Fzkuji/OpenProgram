// The service that hosts a folder's repository, as the worker names it
// (openprogram/state/worktree/git_hosts.py), and what that service calls a
// pull request. Plain TypeScript so tests and the terminal interface load it.

export interface GitHost {
  /** "" is a server nobody has named yet. */
  kind: "github" | "gitlab" | "bitbucket" | "azure" | "";
  /** GitHub, GitLab, Bitbucket, Azure DevOps, or the host of an unknown server. */
  name: string;
  host: string;
  /** The page of the branch, or of the repository. */
  url: string;
  /** The web address of a GitLab server. */
  address?: string;
  /** What a refused request was sent with: a token entered here, `glab`, or nothing. */
  sign_in?: "token" | "glab" | "";
}

export interface HostWords {
  isGitLab: boolean;
  service: string;
  one: string;
  many: string;
  /** Before a number: #12, !12. */
  mark: string;
  zh: string;
  zhLong: string;
  /** Between Chinese characters and `zh`: PR is set off by a space. */
  gap: string;
}

const GITHUB: HostWords = {
  isGitLab: false, service: "GitHub", one: "pull request", many: "pull requests", mark: "#", zh: "PR", zhLong: "拉取请求", gap: " ",
};
const GITLAB: HostWords = {
  isGitLab: true, service: "GitLab", one: "merge request", many: "merge requests", mark: "!", zh: "合并请求", zhLong: "合并请求", gap: "",
};

/** The words for a host, or for the address of a pull or merge request. */
export function hostWords(of: GitHost | string | null | undefined): HostWords {
  const isGitLab = typeof of === "string" ? of.includes("/-/merge_requests/") : of?.kind === "gitlab";
  return isGitLab ? GITLAB : GITHUB;
}

export const capital = (word: string): string => word.charAt(0).toUpperCase() + word.slice(1);

/** Whether the App can read pull requests there. */
export const isSupportedHost = (host: GitHost | null | undefined): boolean => host?.kind !== "bitbucket" && host?.kind !== "azure";

/** The page on which a GitLab server makes an access token, with its name and scope filled in. */
export const tokenPage = (address: string): string =>
  `${address}/-/user_settings/personal_access_tokens?name=OpenProgram&scopes=api`;

/** The page with the changed files of a pull or merge request. */
export const changesPage = (url: string): string => (hostWords(url).isGitLab ? `${url}/diffs` : `${url}/files`);
