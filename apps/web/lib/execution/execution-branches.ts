/**
 * The branches a read asks about.
 *
 * The Worker says of each execution which of the asked branches its run is
 * on, and what each branch's sub-agents cost. A branch is asked for by its
 * last message, which moves with every reply; its `key` stays, so an answer
 * still names the branch after the branch has moved on.
 */
export interface ExecutionBranch {
  key: string;
  /** The last message of the branch, and of each branch that counts as part of it. */
  heads: readonly string[];
}

export const NO_BRANCHES: readonly ExecutionBranch[] = [];

/** How a branch is named in a request. */
export const branchParam = (branch: ExecutionBranch): string => branch.heads.join(",");

/** The same string while the same is asked. */
export const branchesAsked = (branches: readonly ExecutionBranch[]): string => branches.map(branchParam).join("\n");

/** The keys of the branches an answer names. */
export function branchKeys(branches: readonly ExecutionBranch[], named: readonly string[]): string[] {
  return branches.filter(branch => named.includes(branchParam(branch))).map(branch => branch.key);
}
