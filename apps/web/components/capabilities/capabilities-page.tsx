"use client";

import { useDeferredValue, useEffect, useMemo, useState } from "react";
import { usePathname } from "next/navigation";
import { TextSearch } from "lucide-react";
import {
  BlocksIcon,
  BookTextIcon,
  GraduationCapIcon,
  PlugZapIcon,
  RefreshCwIcon,
  WorkflowIcon,
} from "@/components/animated-icons";

import { KnowledgePage } from "@/components/knowledge/knowledge-page";
import { McpPage } from "@/components/mcp/mcp-page";
import { PluginsPage } from "@/components/plugins/plugins-page";
import { PROGRAMS_RAIL, ProgramsPage } from "@/components/programs/programs-page";
import { SkillsPage, type SkillsTab } from "@/components/skills/skills-page";
import { Button } from "@/components/ui/button";
import { SearchInput } from "@/components/ui/search-input";
import { RailToggle } from "@/components/ui/secondary-rail";
import {
  MANAGE_HEADER_SEARCH,
  ManagePage,
  ManagePageHeader,
  managePageStyles as shared,
} from "@/components/ui/manage-page";

import { useTranslation } from "@/lib/i18n";
import { pushPath } from "@/lib/nav/shallow-nav";
import { usePluginsStore } from "@/lib/abilities/plugins-store";
import { useSkills } from "@/lib/abilities/skills-store";
import { useRoutines } from "@/lib/routines/routines";

export type CapabilityKind = "programs" | "plugins" | "skills" | "mcp" | "knowledge";

/** Survives remounts when tab routes swap page.tsx. */
let persistedQuery = "";

function kindFromPath(pathname: string): CapabilityKind {
  if (pathname.startsWith("/programs")) return "programs";
  if (pathname.startsWith("/skills")) return "skills";
  if (pathname.startsWith("/mcp")) return "mcp";
  if (pathname.startsWith("/knowledge")) return "knowledge";
  return "plugins";
}

function kindHref(id: string): string {
  if (id === "mcp") return "/mcp";
  return `/${id}`;
}

export function CapabilitiesPage() {
  const pathname = usePathname() || "";
  const { t, text } = useTranslation();
  const [kindOverride, setKindOverride] = useState<{ path: string; kind: CapabilityKind } | null>(null);
  const kind = kindOverride && kindOverride.path === pathname ? kindOverride.kind : kindFromPath(pathname);
  const [query, setQueryState] = useState(persistedQuery);
  // The field takes each key at once; the lists filter a render behind.
  const listQuery = useDeferredValue(query);
  const [mcpReloadNonce, setMcpReloadNonce] = useState(0);
  const [programReloadNonce, setProgramReloadNonce] = useState(0);
  const [knowledgeReloadNonce, setKnowledgeReloadNonce] = useState(0);
  const [skillsTab, setSkillsTab] = useState<SkillsTab>("browse");
  const [searchSkillBody, setSearchSkillBody] = useState(false);
  // Another part of the App asked for the Routines tab (openRoutines).
  const routinesAsked = useRoutines((s) => Boolean(s.asked) || s.showOnce);
  const [followed, setFollowed] = useState(false);
  if (followed !== routinesAsked) {
    setFollowed(routinesAsked);
    if (routinesAsked) setSkillsTab("routines");
  }

  useEffect(() => {
    try { sessionStorage.setItem("op.ability.kind", kind); } catch { /* ignore */ }
  }, [kind]);

  useEffect(() => {
    const onPop = () => setKindOverride({ path: pathname, kind: kindFromPath(window.location.pathname) });
    window.addEventListener("popstate", onPop);
    return () => window.removeEventListener("popstate", onPop);
  }, [pathname]);

  const refreshPlugins = usePluginsStore((s) => s.refresh);
  const fetchSkills = useSkills((s) => s.fetchSkills);
  const fetchRoutines = useRoutines((s) => s.fetch);
  const skillsCount = useSkills((s) => s.skills.length);

  const setQuery = (value: string) => {
    persistedQuery = value;
    setQueryState(value);
  };

  const goKind = (id: string) => {
    setMcpReloadNonce(0);
    setProgramReloadNonce(0);
    setKnowledgeReloadNonce(0);
    const href = kindHref(id);
    setKindOverride({ path: pathname, kind: kindFromPath(href) });
    pushPath(href);
  };

  const actions = useMemo(() => {
    const refresh = (onClick: () => void) => ({
      label: t("sidebar.refresh"),
      onClick,
      icon: RefreshCwIcon,
      iconOnly: true,
    });
    if (kind === "programs") {
      return [refresh(() => setProgramReloadNonce((n) => n + 1))];
    }
    if (kind === "plugins") {
      return [refresh(() => { void refreshPlugins(); })];
    }
    if (kind === "skills") {
      return [refresh(() => { void fetchSkills(); void fetchRoutines(); })];
    }
    if (kind === "knowledge") {
      return [refresh(() => setKnowledgeReloadNonce((n) => n + 1))];
    }
    return [refresh(() => setMcpReloadNonce((n) => n + 1))];
  }, [kind, t, refreshPlugins, fetchSkills, fetchRoutines]);

  return (
    <ManagePage>
        <ManagePageHeader
          title={t("nav.ability")}
          railToggle={kind === "programs" ? (
            <RailToggle
              railKey={PROGRAMS_RAIL}
              controls="programs-rail"
              label={{
                collapse: text("Collapse Programs", "收起程序目录"),
                expand: text("Expand Programs", "展开程序目录"),
              }}
            />
          ) : undefined}
          tabs={[
            { id: "programs", label: t("nav.programs"), icon: WorkflowIcon },
            { id: "plugins", label: t("nav.plugins"), icon: BlocksIcon },
            { id: "skills", label: t("nav.skills"), icon: GraduationCapIcon },
            { id: "mcp", label: t("nav.mcp_short"), icon: PlugZapIcon },
            { id: "knowledge", label: t("nav.knowledge"), icon: BookTextIcon },
          ]}
          activeTab={kind}
          onTabChange={goKind}
          tabLabel={text("Ability types", "能力类型")}
          panelId="ability-panel"
          toolbar={(
            <>
              <SearchInput
                className={MANAGE_HEADER_SEARCH}
                value={query}
                onChange={setQuery}
                placeholder={text("Search abilities…", "搜索能力…")}
                aria-label={text("Search Programs, Plugins, Skills, MCP servers and Knowledge", "搜索程序、插件、技能、MCP 服务器和知识库")}
              />
              {kind === "skills" && skillsTab === "browse" && skillsCount > 0 && (
                <Button
                  type="button"
                  variant="elevated"
                  size="default"
                  onClick={() => setSearchSkillBody((v) => !v)}
                  aria-pressed={searchSkillBody}
                  title={searchSkillBody
                    ? text("Searching name + description + body", "正在搜索名称、描述和正文")
                    : text("Click to also search SKILL.md body", "点击后同时搜索 SKILL.md 正文")}
                >
                  <TextSearch size={16} aria-hidden />
                  {text("Search SKILL.md", "搜索 SKILL.md")}
                </Button>
              )}
            </>
          )}
          actions={actions}
        />
        <div
          id="ability-panel"
          role="tabpanel"
          aria-labelledby={`ability-panel-tab-${kind}`}
          className={shared.panel}
        >
        {kind === "programs" && (
          <ProgramsPage
            embedded
            query={listQuery}
            reloadNonce={programReloadNonce}
          />
        )}
        {kind === "plugins" && (
          <PluginsPage
            embedded
            query={listQuery}
          />
        )}
        {kind === "skills" && (
          <SkillsPage
            embedded
            query={listQuery}
            activeTab={skillsTab}
            searchBody={searchSkillBody}
            onSearchBodyChange={setSearchSkillBody}
            onTabChange={setSkillsTab}
          />
        )}
        {kind === "mcp" && (
          <McpPage
            embedded
            query={listQuery}
            reloadNonce={mcpReloadNonce}
          />
        )}
        {kind === "knowledge" && (
          <KnowledgePage
            query={listQuery}
            reloadNonce={knowledgeReloadNonce}
          />
        )}
        </div>
    </ManagePage>
  );
}
