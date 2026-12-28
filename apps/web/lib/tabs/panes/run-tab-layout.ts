import {
  findCenterTabGroup,
  focusCenterTabGroupMember,
  groupCenterTabs,
  type CenterTabGroup,
} from "../center-tab-groups.ts";
import { runTabId } from "../center-tab-ids.ts";
import type { CenterTab } from "../store/types.ts";

export interface OpenRunTabOptions {
  rootNodeId?: string;
  label?: string;
  beside?: boolean;
}

export function openRunTabLayout(
  tabsBefore: readonly CenterTab[],
  groupsBefore: readonly CenterTabGroup[],
  sessionId: string,
  options: OpenRunTabOptions = {},
  activeId?: string | null,
): { id: string; tabs: CenterTab[]; groups: CenterTabGroup[] } {
  const rootNodeId = options.rootNodeId?.trim() || undefined;
  const id = runTabId(sessionId, rootNodeId);
  const before = tabsBefore.find((tab) => tab.id === id);
  const label = options.label?.trim() || before?.runLabel;
  const context: Partial<CenterTab> = {
    runSessionId: sessionId,
    ...(rootNodeId ? { runRootNodeId: rootNodeId } : { runRootNodeId: undefined }),
    ...(label ? { runLabel: label, title: label } : {}),
  };

  let tabs: CenterTab[] = before
    ? tabsBefore.map((tab) => (tab.id === id ? { ...tab, ...context } : tab))
    : [
        ...tabsBefore,
        {
          id,
          kind: "run" as const,
          title: label || "",
          runSessionId: sessionId,
          ...(rootNodeId ? { runRootNodeId: rootNodeId } : {}),
          ...(label ? { runLabel: label } : {}),
        },
      ];

  let groups = [...groupsBefore];
  const shouldGroup = options.beside !== false;
  const chatId =
    (
      tabs.find((tab) => tab.id === activeId && tab.kind === "session" && tab.sessionId === sessionId)
      ?? tabs.find((tab) => tab.kind === "session" && tab.sessionId === sessionId)
    )?.id ?? "";
  const runGroup = findCenterTabGroup(groups, id);
  const chatGroup = findCenterTabGroup(groups, chatId);

  if (shouldGroup && !runGroup && !chatGroup && tabs.some((tab) => tab.id === chatId)) {
    const grouped = groupCenterTabs(
      { tabIds: tabs.map((tab) => tab.id), groups },
      id,
      chatId,
      1,
      `g:run:${sessionId}:${rootNodeId || "session"}`,
    );
    if (grouped.accepted) {
      const byId = new Map(tabs.map((tab) => [tab.id, tab]));
      tabs = grouped.layout.tabIds.flatMap((tabId) => {
        const tab = byId.get(tabId);
        return tab ? [tab] : [];
      });
      groups = grouped.layout.groups;
    }
  } else if (runGroup) {
    const focused = focusCenterTabGroupMember(
      { tabIds: tabs.map((tab) => tab.id), groups },
      runGroup.id,
      id,
    );
    groups = focused.groups;
  }

  return { id, tabs, groups };
}
