/**
 * Which git pill owns a repository.
 *
 * Two working folders can sit in the same Git checkout (the project root
 * and one of its subfolders, say). Their branch and PR are the same, so
 * only one pill should show; it counts the changes of its own folder and
 * names those around it apart. Each mounted pill claims its checkout root
 * with an order (the project folder first, then working folders in list
 * order); the lowest order wins and the rest hide.
 * Separate worktrees have separate roots, so each keeps its own pill; so do
 * two checkouts at the same path on different machines.
 */
import { useEffect, useSyncExternalStore } from "react";

type Claim = { checkout: string; order: number };

const claims = new Map<string, Claim>();
const listeners = new Set<() => void>();
let version = 0;

function emit() {
  version += 1;
  for (const listener of listeners) listener();
}

function subscribe(listener: () => void) {
  listeners.add(listener);
  return () => listeners.delete(listener);
}

function owns(id: string): boolean {
  const mine = claims.get(id);
  if (!mine) return true;
  for (const [otherId, other] of claims) {
    if (otherId === id || other.checkout !== mine.checkout) continue;
    if (other.order < mine.order || (other.order === mine.order && otherId < id)) return false;
  }
  return true;
}

/** True while this pill is the visible one for its checkout root on that machine. */
export function useGitRepoClaim(id: string, root: string | null, order: number, machineId = ""): boolean {
  useEffect(() => {
    if (!root) return;
    claims.set(id, { checkout: `${machineId}\u0000${root}`, order });
    emit();
    return () => {
      claims.delete(id);
      emit();
    };
  }, [id, root, order, machineId]);
  return useSyncExternalStore(
    subscribe,
    () => `${version}:${owns(id)}`,
    () => "0:true",
  ).endsWith("true");
}

interface PullsOpener { chatKey: string | null; order: number; open: () => void }
const pullsOpeners = new Map<string, PullsOpener>();

/** Offer this pill's pull request window to the command palette; null where
 *  the pill has none (hidden, on another machine, no remote). */
export function usePullRequestsOpener(id: string, chatKey: string | null, order: number, open: (() => void) | null) {
  useEffect(() => {
    if (!open) return;
    pullsOpeners.set(id, { chatKey, order, open });
    return () => { pullsOpeners.delete(id); };
  }, [id, chatKey, order, open]);
}

/** Opens the pull requests of the active chat's repository, or of the one
 *  shown when that chat has none; null when no pill has any. */
export function pullRequestsOpener(activeChatKey: string | null): (() => void) | null {
  const all = [...pullsOpeners.values()].sort((a, b) => a.order - b.order);
  return (all.find((each) => each.chatKey === activeChatKey) ?? all[0])?.open ?? null;
}

/** Tell every pill on a checkout that its git state changed. */
export function notifyGitChanged(root?: string | null) {
  window.dispatchEvent(new CustomEvent("op:git-changed", { detail: { root: root ?? null } }));
}
