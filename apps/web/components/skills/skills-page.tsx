"use client";

import { useEffect, useState } from "react";
import { useSkills } from "@/lib/abilities/skills-store";
import { useCurrentProject } from "@/lib/files/files-shared";
import { SkillsList } from "./skills-list";
import { NewSkillDialog } from "./new-skill-dialog";
import { DiscoverySources } from "./discovery";
import { RoutinesList } from "@/components/routines/routines-list";
import { ManagePageHeader, ManageSubnav, managePageStyles as styles } from "@/components/ui/manage-page";
import { useTranslation } from "@/lib/i18n";
import { PlusIcon } from "@/components/animated-icons";

export type SkillsTab = "browse" | "routines" | "discovery";

export function SkillsPage({
  embedded,
  query,
  activeTab: activeTabProp,
  searchBody,
  onSearchBodyChange,
  onTabChange,
  newOpen: newOpenProp,
  onNewClose,
}: {
  embedded?: boolean;
  query?: string;
  activeTab?: SkillsTab;
  searchBody?: boolean;
  onSearchBodyChange?: (next: boolean) => void;
  onTabChange?: (tab: SkillsTab) => void;
  newOpen?: boolean;
  onNewClose?: () => void;
} = {}) {
  const { t, text } = useTranslation();
  const { skills, fetchSkills, setProject, ready } = useSkills();
  // The project of the chat the person is in; undefined until it is known.
  const project = useCurrentProject();
  const projectId = project === undefined ? undefined : project && !project.is_default ? project.id : "";
  const [localTab, setLocalTab] = useState<SkillsTab>("browse");
  const tab = activeTabProp ?? localTab;
  const [localNewOpen, setLocalNewOpen] = useState(false);
  const newOpen = newOpenProp ?? localNewOpen;
  const closeNew = onNewClose ?? (() => setLocalNewOpen(false));
  const [importing, setImporting] = useState(false);

  useEffect(() => { fetchSkills(); }, [fetchSkills]);
  useEffect(() => { if (projectId !== undefined) setProject(projectId); }, [projectId, setProject]);

  const handleTabChange = (next: SkillsTab) => {
    if (activeTabProp === undefined) setLocalTab(next);
    onTabChange?.(next);
  };

  const tabs = [
    { id: "browse", label: text("Installed", "已安装"), count: ready ? skills.length : undefined },
    { id: "routines", label: text("Routines", "Routines") },
    { id: "discovery", label: text("Discover", "发现") },
  ];
  const enabledCount = skills.filter((skill) => skill.enabled && skill.trusted !== false).length;

  // Until the first list arrives the panel stays empty: "No skills yet"
  // then would be untrue. Later visits draw the kept list at once.
  const body = tab === "browse"
    ? ready ? (
        <SkillsList
          externalFilter={query}
          searchBody={searchBody}
          onSearchBodyChange={onSearchBodyChange}
          onAddSkill={() => setLocalNewOpen(true)}
          onOpenDiscover={() => handleTabChange("discovery")}
          projectName={projectId ? project?.name : undefined}
        />
      ) : null
    : tab === "routines"
      ? <RoutinesList query={query} importing={importing} onImport={setImporting} />
      : <DiscoverySources query={query} />;

  const content = (
    <>
      <ManageSubnav
        tabs={tabs}
        activeTab={tab}
        onTabChange={(id) => handleTabChange(id as SkillsTab)}
        summary={ready ? text(`${enabledCount} available`, `可用 ${enabledCount} 个`) : undefined}
        action={{
          label: tab === "routines" ? text("Import a routine", "导入 routine") : text("Add skill", "添加技能"),
          onClick: () => (tab === "routines" ? setImporting(true) : setLocalNewOpen(true)),
          icon: PlusIcon,
          primary: tab !== "routines",
        }}
        ariaLabel={text("Skill sections", "技能分区")}
        panelId="skills-panel"
      />
      <div
        id="skills-panel"
        role="tabpanel"
        aria-labelledby={`skills-panel-tab-${tab}`}
        className={styles.body}
      >{body}</div>
      <NewSkillDialog open={newOpen} onClose={closeNew} />
    </>
  );

  if (embedded) return content;

  return (
    <div className="main" style={{ minWidth: 0, overflow: "hidden" }}>
    <div className={styles.view}>
      <ManagePageHeader
        title={t("nav.skills")}
        actions={[
          { label: t("sidebar.refresh"), onClick: () => { void fetchSkills(); } },
        ]}
      />
      {content}
    </div>
    </div>
  );
}
