"use client";

import { FolderTrustRow } from "@/components/folder-trust/folder-trust-row";
import { KnowledgeUseSection } from "@/components/knowledge/knowledge-use-section";
import { CommandsSection } from "./commands-section";
import { ComputerUseAppsSection } from "./computer-use-apps-section";
import { PermissionsSection } from "./permissions-section";
import { ProjectConfigSection } from "./project-config-section";
import { RuleFilesSection } from "./rule-files-section";

/** What the Settings tab of a project shows. */
export function ProjectSettingsTab({ projectId, isDefault }: { projectId: string; isDefault: boolean }) {
  return (
    <>
      <ProjectConfigSection projectId={projectId} />
      {isDefault ? null : <CommandsSection projectId={projectId} />}
      {isDefault ? null : <FolderTrustRow key={projectId} target={{ project_id: projectId }} />}
      <RuleFilesSection projectId={projectId} />
      <KnowledgeUseSection key={`knowledge-${projectId}`} kind="projects" member={projectId} />
      <ComputerUseAppsSection projectId={projectId} />
      <PermissionsSection projectId={projectId} />
    </>
  );
}
