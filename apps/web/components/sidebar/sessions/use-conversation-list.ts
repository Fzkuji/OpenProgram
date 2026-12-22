"use client";

import { useCallback, useEffect, useMemo, useRef, useSyncExternalStore } from "react";
import { useSessionStore } from "@/lib/session-store";
import { activityTs, ConversationView, type ViewContent, type ViewSpec } from "@/lib/session-store/conversation-views";
import { runningConversations, subscribeRunningConversations } from "@/lib/chat/run/running-conversations";
import { LOCAL_DAY, useNow } from "@/lib/clock/use-now";
import { LOCAL_ID } from "@/lib/machines/store";
import { pinnedProjectIds, type RecentsView } from "@/lib/prefs/recents-view";
import { inProject, projectOwners, type ProjectGroupSource } from "@/lib/projects/project-groups";
import { listView } from "./sections";

const isRunning = (id: string) => runningConversations().has(id);

/** A view of the conversations and of what runs in them, as a store for React. */
class LiveView {
  readonly view: ConversationView;
  private running = runningConversations();

  constructor(spec: ViewSpec) {
    this.view = new ConversationView(spec);
  }

  readonly subscribe = (listener: () => void) => {
    const off = [useSessionStore.subscribe(listener), subscribeRunningConversations(listener), this.view.subscribe(listener)];
    return () => { for (const stop of off) stop(); };
  };

  readonly read = (): ViewContent => {
    this.view.sync(useSessionStore.getState().conversations);
    const before = this.running;
    const now = runningConversations();
    if (now !== before) {
      this.running = now;
      // A run that starts or ends places its conversation again.
      this.view.touch([...before, ...now].filter((id) => before.has(id) !== now.has(id)));
    }
    return this.view.content;
  };
}

const useLive = (live: LiveView) => useSyncExternalStore(live.subscribe, live.read, live.read);

/**
 * The sidebar's list as its view settings ask for it: `list` is what it
 * holds, `view` finds a conversation in it. Each change of a conversation
 * is taken in as it comes and leaves the groups it is not in as they are;
 * another setting makes another view.
 */
export function useConversationList(view: RecentsView, projects: readonly ProjectGroupSource[]) {
  const today = useNow(LOCAL_DAY) / 1000;
  const projectMode = view.groupBy === "project";
  const owners = useMemo(() => projectOwners(projects), [projects]);
  const defaultId = projects.find((project) => project.is_default)?.id ?? null;
  const projectOf = useCallback((id: string) => owners.get(id) ?? defaultId, [owners, defaultId]);

  const { groupBy, status, source, lastActivity, show, sort, sortDirection, project, pinnedProjects, defaultUnpinned, pinnedMachines } = view;
  const wholePinned = useMemo(() => {
    const ids = new Set(pinnedProjectIds(view, defaultId ?? undefined));
    if (pinnedMachines.length) {
      const machines = new Set(pinnedMachines);
      for (const each of projects) {
        if (machines.has(each.machine_id ?? LOCAL_ID)) ids.add(each.id);
      }
    }
    return ids;
    // Only pin preferences affect whole-pinned membership.
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [pinnedProjects, defaultUnpinned, pinnedMachines, defaultId, projects]);
  const shown = useMemo(() => new LiveView(listView({
    groupBy, status, source, lastActivity, show, sort, sortDirection, projectOf,
    isPinnedProject: (id) => wholePinned.has(id), isRunning, today,
    onlyIn: project && project !== "all" ? inProject(projects, owners, project) : null,
  })), [groupBy, status, source, lastActivity, show, sort, sortDirection, project, projects, owners, projectOf, wholePinned, today]);
  const list = useLive(shown);

  // A project's place follows every chat it has, also archived and filtered ones.
  const latest = useLive(useMemo(() => new LiveView({
    fields: ["updated_at", "created_at"],
    groupOf: (row) => projectMode ? projectOf(row.id) : null,
    compare: (a, b) => activityTs(b) - activityTs(a),
  }), [projectMode, projectOf]));

  // While the pointer is over the list the rows hold still: a background
  // run or a synced conversation would pull away the row about to be
  // clicked. They sort again, in one step, when it leaves.
  const pointerOver = useRef(false);
  useEffect(() => {
    shown.view.hold(pointerOver.current);
    const element = document.getElementById("convList");
    const hold = (event: Event) => {
      pointerOver.current = event.type === "pointerenter";
      shown.view.hold(pointerOver.current);
    };
    element?.addEventListener("pointerenter", hold);
    element?.addEventListener("pointerleave", hold);
    return () => {
      element?.removeEventListener("pointerenter", hold);
      element?.removeEventListener("pointerleave", hold);
    };
  }, [shown]);

  return { list, view: shown.view, latest, projectMode, projectOf, owners, defaultId, today };
}
