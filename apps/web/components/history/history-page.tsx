"use client";

import { useCallback, useDeferredValue, useEffect, useMemo, useState } from "react";
import { usePathname, useRouter } from "next/navigation";
import { PlusIcon, SettingsIcon } from "@/components/animated-icons";

import { PROJECTS_RAIL, ProjectsPage, type ProjectTab } from "@/components/projects/projects-page";
import { RailToggle, useRailOpen } from "@/components/ui/secondary-rail";
import { SearchInput } from "@/components/ui/search-input";
import { MANAGE_HEADER_SEARCH, ManagePage, ManagePageHeader, managePageStyles as shared } from "@/components/ui/manage-page";
import { useTranslation } from "@/lib/i18n";
import { usePhoneViewport } from "@/lib/layout/phone";
import { useSessionStore } from "@/lib/session-store";
import { openNewChat } from "@/lib/tabs/navigation/open-session";
import { tabFromLocation, tabSupportsSearch } from "./history-url";

import styles from "./history-page.module.css";

/** Survives remounts when tab routes swap page.tsx. */
let persistedQuery = "";

/**
 * History is organised by project: every project (the home project
 * included) lists its own chats and memory. The old /chats, /projects and
 * /memory routes land here and pick the matching tab.
 */
export function HistoryPage() {
  const pathname = usePathname() || "";
  const router = useRouter();
  const { t, text } = useTranslation();
  const phone = usePhoneViewport();
  const [railOpen] = useRailOpen(PROJECTS_RAIL);
  const initialLocationTab = () =>
    tabFromLocation(pathname, typeof window !== "undefined" ? window.location.search : "");
  const [initialTab, setInitialTab] = useState<ProjectTab>(initialLocationTab);
  const [activeTab, setActiveTab] = useState<ProjectTab>(initialLocationTab);
  const [selectedProjectId, setSelectedProjectId] = useState<string | null>(null);
  const [query, setQueryState] = useState(persistedQuery);
  const [projectQuery, setProjectQuery] = useState("");
  // The field takes each key at once; the project page filters a render behind.
  const listQuery = useDeferredValue(query);
  const deferredProjectQuery = useDeferredValue(projectQuery);

  useEffect(() => {
    const onPop = () => {
      const nextTab = tabFromLocation(window.location.pathname, window.location.search);
      setInitialTab(nextTab);
      setActiveTab(nextTab);
    };
    window.addEventListener("popstate", onPop);
    return () => window.removeEventListener("popstate", onPop);
  }, []);

  const setQuery = (value: string) => {
    persistedQuery = value;
    setQueryState(value);
  };

  const startNewChatInProject = useCallback(() => {
    const draftId = openNewChat({ fresh: true });
    if (selectedProjectId) {
      useSessionStore.getState().setPendingProject(draftId, selectedProjectId);
      window.dispatchEvent(new Event("project-changed"));
    }
  }, [selectedProjectId]);

  const phoneProjectListMode = phone && railOpen;
  const showSearch = phoneProjectListMode || tabSupportsSearch(activeTab);
  const searchPlaceholder = phoneProjectListMode
    ? text("Search projects...", "搜索项目...")
    : activeTab === "chats"
      ? text("Search chats...", "搜索会话...")
      : activeTab === "board"
        ? text("Search tasks...", "搜索任务...")
      : activeTab === "workbenches"
        ? text("Search workbenches...", "搜索工作台...")
        : text("Search memory...", "搜索记忆...");

  const actions = useMemo(() => {
    if (phoneProjectListMode) return [];
    if (activeTab === "memory") {
      return [
        { label: text("Memory settings", "记忆设置"), onClick: () => router.push("/settings/memory"), icon: SettingsIcon },
      ];
    }
    if (activeTab === "chats") {
      return [
        { label: text("New chat", "新会话"), onClick: startNewChatInProject, icon: PlusIcon },
      ];
    }
    return [];
  }, [phoneProjectListMode, activeTab, text, router, startNewChatInProject]);

  return (
    <ManagePage className={styles.page}>
      <ManagePageHeader
        title={t("nav.history")}
        railToggle={(
          <RailToggle
            railKey={PROJECTS_RAIL}
            controls="projects-rail"
            label={{ collapse: text("Collapse projects", "收起项目列表"), expand: text("Expand projects", "展开项目列表") }}
          />
        )}
        toolbar={showSearch ? (
          <SearchInput
            className={MANAGE_HEADER_SEARCH}
            value={phoneProjectListMode ? projectQuery : query}
            onChange={phoneProjectListMode ? setProjectQuery : setQuery}
            placeholder={searchPlaceholder}
          />
        ) : undefined}
        actions={actions}
      />
      <div className={shared.panel}>
        <ProjectsPage
          embedded
          query={listQuery}
          projectQuery={phoneProjectListMode ? deferredProjectQuery : undefined}
          initialTab={initialTab}
          onTabChange={setActiveTab}
          onProjectChange={setSelectedProjectId}
        />
      </div>
    </ManagePage>
  );
}
