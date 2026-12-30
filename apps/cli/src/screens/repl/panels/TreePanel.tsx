/**
 * /tree: interactive conversation DAG tree and branch switcher.
 *
 * Reads the conversation's DAG graph and branch tips from the Worker's
 * `list_branches` WS action (`include_graph: true, graph_visible: true`),
 * renders the branch topology with Unicode box-drawing guides, and checks
 * out the chosen node or branch tip via the shared checkout flow.
 */
import React, { useEffect, useMemo } from 'react';
import { agoText } from '../../../../../web/lib/i18n/format.ts';
import { Picker, type PickerItem } from '../../../components/Picker.js';
import { askWorker } from '../../../commands/controlRequests.js';
import { tr } from '../../../i18n.js';
import { plainText, useLoaded } from '../../../utils/workerApi.js';
import type { BranchRow } from '../types.js';
import { PanelNote, type PanelProps } from './panel.js';

const LOAD_TIMEOUT_MS = 20_000;

export interface DagGraphNode {
  id: string;
  predecessor?: string | null;
  caller?: string | null;
  role?: string | null;
  display?: string | null;
  preview?: string | null;
  branch_name?: string | null;
  created_at?: number | null;
  status?: string | null;
  _lane?: number;
  _depth?: number;
}

export interface BranchesDagPayload {
  session_id?: string;
  branches?: BranchRow[];
  active?: string | null;
  trunk_head?: string | null;
  graph?: DagGraphNode[];
}

export interface TreeRow {
  msgId: string;
  label: string;
  description: string;
  isHead: boolean;
  isBranchTip: boolean;
  branchName?: string;
  keywords: string;
}

function isChainTurn(node: DagGraphNode): boolean {
  if (!node?.id) return false;
  if (node.display === 'root' || node.display === 'runtime') return false;
  if (node.role !== 'user' && node.role !== 'assistant' && node.role !== 'llm') return false;
  return !node.caller || node.caller === 'ROOT';
}

function roleTag(role: string | null | undefined): string {
  return role === 'user' ? tr('You', '你') : tr('AI', 'AI');
}

function nodePreview(node: DagGraphNode): string {
  const clean = plainText(node.preview ?? '', 56);
  return clean || node.id.slice(0, 8);
}

/** Build ordered interactive tree rows with Unicode branch guides from a
 *  Worker `branches_list` payload (with or without `graph`). */
export function buildTreeRows(payload: BranchesDagPayload, now: number = Date.now()): TreeRow[] {
  const branches = Array.isArray(payload.branches) ? payload.branches : [];
  const branchByHead = new Map<string, BranchRow>();
  for (const branch of branches) {
    if (branch?.head_msg_id) branchByHead.set(branch.head_msg_id, branch);
  }
  const activeHead = payload.active ?? branches.find((b) => b.active)?.head_msg_id ?? null;
  const graph = Array.isArray(payload.graph) ? payload.graph : [];

  const allById = new Map<string, DagGraphNode>();
  const visible: DagGraphNode[] = [];
  const visibleIds = new Set<string>();
  const orderIndex = new Map<string, number>();

  for (const node of graph) {
    if (!node?.id) continue;
    allById.set(node.id, node);
    if (isChainTurn(node)) {
      orderIndex.set(node.id, visible.length);
      visible.push(node);
      visibleIds.add(node.id);
    }
  }

  // Fallback when graph is omitted or has no visible turns: render branch tips as a tree.
  if (visible.length === 0) {
    return branches.map((branch, idx) => {
      const isLast = idx === branches.length - 1;
      const connector = branches.length > 1 ? (isLast ? '└─ ' : '├─ ') : '';
      const isHead = Boolean(branch.active || (activeHead && branch.head_msg_id === activeHead));
      const when = agoText(tr, branch.created_at, now);
      const meta = [
        isHead ? 'HEAD' : '',
        branch.is_named ? tr('named', '已命名') : '',
        branch.head_msg_id.slice(0, 8),
        when,
      ].filter(Boolean).join(' · ');
      return {
        msgId: branch.head_msg_id,
        label: `${connector}${branch.name}`,
        description: meta,
        isHead,
        isBranchTip: true,
        branchName: branch.name,
        keywords: [branch.name, branch.head_msg_id, isHead ? 'head' : '', 'branch'].filter(Boolean).join(' '),
      };
    });
  }

  // Resolve each visible turn's nearest visible ancestor across any hidden/root intermediates.
  const parentOf = new Map<string, string | null>();
  const childrenOf = new Map<string, DagGraphNode[]>();
  const roots: DagGraphNode[] = [];

  for (const node of visible) {
    let cur = node.predecessor ?? null;
    const seen = new Set<string>([node.id]);
    let ancestor: string | null = null;
    while (cur && !seen.has(cur)) {
      seen.add(cur);
      if (visibleIds.has(cur)) {
        ancestor = cur;
        break;
      }
      cur = allById.get(cur)?.predecessor ?? null;
    }
    parentOf.set(node.id, ancestor);
    if (ancestor) {
      const siblings = childrenOf.get(ancestor);
      if (siblings) siblings.push(node);
      else childrenOf.set(ancestor, [node]);
    } else {
      roots.push(node);
    }
  }

  // Identify nodes on the active HEAD path so the active line sorts cleanly first at forks.
  const onActivePath = new Set<string>();
  let walk = activeHead;
  while (walk && !onActivePath.has(walk)) {
    onActivePath.add(walk);
    walk = parentOf.get(walk) ?? null;
  }

  const sortSiblings = (list: DagGraphNode[]) => {
    list.sort((a, b) => {
      const aLane = typeof a._lane === 'number' ? a._lane : 999;
      const bLane = typeof b._lane === 'number' ? b._lane : 999;
      if (aLane !== bLane) return aLane - bLane;
      const aActive = onActivePath.has(a.id) ? 0 : 1;
      const bActive = onActivePath.has(b.id) ? 0 : 1;
      if (aActive !== bActive) return aActive - bActive;
      return (orderIndex.get(a.id) ?? 0) - (orderIndex.get(b.id) ?? 0);
    });
  };
  sortSiblings(roots);
  for (const list of childrenOf.values()) sortSiblings(list);

  const rows: TreeRow[] = [];
  const visited = new Set<string>();

  const walkWithForkGutter = (node: DagGraphNode, gutter: string, connector: string, nextGutter: string) => {
    if (visited.has(node.id)) return;
    visited.add(node.id);
    const branch = branchByHead.get(node.id);
    const isHead = Boolean((activeHead && node.id === activeHead) || branch?.active);
    const isBranchTip = Boolean(branch);
    const branchLabel = branch?.name || node.branch_name || undefined;
    const when = agoText(tr, node.created_at ?? branch?.created_at, now);
    const tag = branchLabel ? `[${branchLabel}]` : '';
    const descParts = [
      tag,
      isHead ? 'HEAD' : isBranchTip ? tr('tip', '分支末梢') : '',
      when,
    ].filter(Boolean);
    rows.push({
      msgId: node.id,
      label: `${gutter}${connector}[${roleTag(node.role)}] ${nodePreview(node)}`,
      description: descParts.join(' · '),
      isHead,
      isBranchTip,
      branchName: branchLabel,
      keywords: [
        node.id,
        branchLabel ?? '',
        node.preview ?? '',
        isHead ? 'head' : '',
        isBranchTip ? 'branch' : '',
      ].filter(Boolean).join(' '),
    });

    const kids = childrenOf.get(node.id) ?? [];
    if (kids.length === 1) {
      // Linear continuation keeps the same column so deep conversations stay compact.
      walkWithForkGutter(kids[0]!, nextGutter, '', nextGutter);
    } else if (kids.length > 1) {
      kids.forEach((child, idx) => {
        const last = idx === kids.length - 1;
        walkWithForkGutter(child, nextGutter, last ? '└─ ' : '├─ ', `${nextGutter}${last ? '  ' : '│ '}`);
      });
    }
  };

  if (roots.length === 1) {
    walkWithForkGutter(roots[0]!, '', '', '');
  } else {
    roots.forEach((root, idx) => {
      const last = idx === roots.length - 1;
      walkWithForkGutter(root, '', last ? '└─ ' : '├─ ', last ? '  ' : '│ ');
    });
  }

  return rows;
}

export type ResolvedTreeTarget =
  | { ok: true; headMsgId: string; label: string; isHead: boolean }
  | { ok: false; reason: 'not_found' }
  | { ok: false; reason: 'ambiguous'; matches: string[] };

/** Resolve a `/tree <target>` branch name or message-id prefix against a
 *  Worker `branches_list` payload into a concrete `head_msg_id`. */
export function resolveTreeBranchTarget(
  rawTarget: string,
  payload: BranchesDagPayload,
): ResolvedTreeTarget {
  const target = rawTarget.trim();
  const branches = Array.isArray(payload.branches) ? payload.branches : [];
  const activeHead = payload.active ?? branches.find((b) => b.active)?.head_msg_id ?? null;
  const toResult = (branch: BranchRow): ResolvedTreeTarget => ({
    ok: true,
    headMsgId: branch.head_msg_id,
    label: branch.name || branch.head_msg_id.slice(0, 8),
    isHead: Boolean(branch.active || (activeHead && branch.head_msg_id === activeHead)),
  });
  const lower = target.toLowerCase();

  // 1. Exact head_msg_id match.
  const exactId = branches.find((b) => b.head_msg_id === target);
  if (exactId) return toResult(exactId);

  // 2. Exact branch name match (case-sensitive first, then case-insensitive).
  const exactNames = branches.filter((b) => b.name === target);
  if (exactNames.length === 1) return toResult(exactNames[0]!);
  if (exactNames.length > 1) {
    return {
      ok: false,
      reason: 'ambiguous',
      matches: exactNames.map((b) => `${b.name} (${b.head_msg_id.slice(0, 8)})`),
    };
  }
  const ciNames = branches.filter((b) => b.name.toLowerCase() === lower);
  if (ciNames.length === 1) return toResult(ciNames[0]!);
  if (ciNames.length > 1) {
    return {
      ok: false,
      reason: 'ambiguous',
      matches: ciNames.map((b) => `${b.name} (${b.head_msg_id.slice(0, 8)})`),
    };
  }

  // 3. Unique head_msg_id prefix match.
  const prefixMatches = branches.filter((b) => b.head_msg_id.toLowerCase().startsWith(lower));
  if (prefixMatches.length === 1) return toResult(prefixMatches[0]!);
  if (prefixMatches.length > 1) {
    return {
      ok: false,
      reason: 'ambiguous',
      matches: prefixMatches.map((b) => `${b.name} (${b.head_msg_id.slice(0, 8)})`),
    };
  }

  // 4. Optional graph node ID match (exact or unique prefix) when graph is present.
  const graph = Array.isArray(payload.graph) ? payload.graph : [];
  const exactNode = graph.find((n) => n?.id === target);
  if (exactNode) {
    return {
      ok: true,
      headMsgId: exactNode.id,
      label: exactNode.branch_name || exactNode.id.slice(0, 8),
      isHead: Boolean(activeHead && exactNode.id === activeHead),
    };
  }
  const nodePrefixes = graph.filter((n) => n?.id && n.id.toLowerCase().startsWith(lower));
  if (nodePrefixes.length === 1) {
    const node = nodePrefixes[0]!;
    return {
      ok: true,
      headMsgId: node.id,
      label: node.branch_name || node.id.slice(0, 8),
      isHead: Boolean(activeHead && node.id === activeHead),
    };
  }
  if (nodePrefixes.length > 1) {
    return {
      ok: false,
      reason: 'ambiguous',
      matches: nodePrefixes.slice(0, 5).map((n) => n.id.slice(0, 8)),
    };
  }

  return { ok: false, reason: 'not_found' };
}

/** Resolve `/tree <branch-or-id>` via `list_branches` and check out its `head_msg_id`. */
export async function checkoutTreeTarget(
  target: string,
  ctx: {
    client: PanelProps['client'];
    sessionId: string;
    pushSystem: (text: string) => void;
    checkoutBranch: (headMsgId: string) => void;
  },
): Promise<void> {
  const answer = await askWorker<BranchesDagPayload>(
    ctx.client,
    { action: 'list_branches', session_id: ctx.sessionId, include_graph: false },
    'branches_list',
    LOAD_TIMEOUT_MS,
  );
  if (!answer.ok) {
    ctx.pushSystem(tr(
      `Couldn't load branches: ${answer.reason}`,
      `无法加载分支列表：${answer.reason}`,
    ));
    return;
  }
  const resolved = resolveTreeBranchTarget(target, answer.data);
  if (!resolved.ok) {
    if (resolved.reason === 'ambiguous') {
      ctx.pushSystem(tr(
        `Ambiguous branch target "${target}": matches ${resolved.matches.join(', ')}. Use a longer ID or run /tree.`,
        `分支目标「${target}」有歧义：匹配到 ${resolved.matches.join('、')}。请指定更长的 ID 或运行 /tree。`,
      ));
    } else {
      ctx.pushSystem(tr(
        `No branch matches "${target}". Run /tree to browse branches.`,
        `未找到匹配「${target}」的分支。运行 /tree 浏览全部分支。`,
      ));
    }
    return;
  }
  if (resolved.isHead) {
    ctx.pushSystem(tr(
      `Already on "${resolved.label}" (HEAD).`,
      `当前已位于「${resolved.label}」（HEAD）。`,
    ));
    return;
  }
  ctx.checkoutBranch(resolved.headMsgId);
}

interface TreePanelProps extends PanelProps {
  sessionId: string;
  checkoutBranch: (headMsgId: string) => void;
}

export function TreePanel({ client, sessionId, say, close, checkoutBranch }: TreePanelProps) {
  const { data, error, loading, reload } = useLoaded(async () => {
    const answer = await askWorker<BranchesDagPayload>(
      client,
      { action: 'list_branches', session_id: sessionId, include_graph: true, graph_visible: true },
      'branches_list',
      LOAD_TIMEOUT_MS,
    );
    if (!answer.ok) throw new Error(answer.reason);
    return answer.data;
  });

  // Tell the Worker the DAG tree view closed so live polls skip graph assembly.
  useEffect(() => () => {
    if (client.getState() === 'connected') {
      client.send({ action: 'list_branches', session_id: sessionId, graph_visible: false });
    }
  }, [client, sessionId]);

  const now = useMemo(() => (data ? Date.now() : 0), [data]);
  const rows = useMemo(() => (data ? buildTreeRows(data, now) : []), [data, now]);

  if (!data) {
    return error && !loading
      ? <PanelNote
          title={tr('Conversation tree', '对话分支树')}
          tone="error"
          lines={[tr(`Couldn't load the conversation tree: ${error}`, `无法加载对话分支树：${error}`)]}
          onClose={close}
          onRetry={reload}
        />
      : <PanelNote
          title={tr('Conversation tree', '对话分支树')}
          lines={[tr('Loading conversation DAG…', '正在加载对话分支树…')]}
          onClose={close}
        />;
  }

  if (!rows.length) {
    return (
      <PanelNote
        title={tr('Conversation tree', '对话分支树')}
        lines={[tr('No turns or branches in this conversation yet.', '此对话中还没有分支或消息节点。')]}
        onClose={close}
      />
    );
  }

  const branchCount = data.branches?.length ?? 0;
  const title = branchCount > 0
    ? tr(`Conversation tree (${branchCount} ${branchCount === 1 ? 'branch' : 'branches'}) — Enter to checkout`, `对话分支树（${branchCount} 个分支）— enter 检出`)
    : tr('Conversation tree — Enter to checkout', '对话分支树 — enter 检出');

  const items: PickerItem<TreeRow>[] = rows.map((row) => ({
    label: row.label,
    description: row.description,
    value: row,
    keywords: row.keywords,
    mark: row.isHead
      ? { glyph: '★', tone: 'success' }
      : row.isBranchTip
        ? { glyph: '◆', tone: 'primary' }
        : { glyph: '·', tone: 'muted' },
  }));

  return (
    <Picker
      title={title}
      items={items}
      labelShare={0.62}
      maxVisible={18}
      onSelect={({ value }) => {
        if (value.isHead) {
          say(tr('Already on HEAD.', '当前已位于 HEAD。'));
          close();
          return;
        }
        close();
        checkoutBranch(value.msgId);
      }}
      onCancel={close}
    />
  );
}
