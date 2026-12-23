"use client";

import { FileText } from "lucide-react";

import { FileTree } from "@/components/files/tree/file-tree";
import { useTranslation } from "@/lib/i18n";
import { useCurrentProject } from "@/lib/files/files-shared";
import { projectFilesReadable, useMachines } from "@/lib/machines/store";
import styles from "../pages/pages.module.css";

export function FilesPage() {
  const { text } = useTranslation();
  const project = useCurrentProject();
  const filesReadable = useMachines((s) => projectFilesReadable(project, s.items));

  if (project === undefined) return <div className={styles.filesPage} />;
  if (!project) {
    return (
      <div className={styles.filesPageEmpty}>
        <FileText size={24} aria-hidden="true" />
        <span>{text("Choose a project to browse files.", "选择项目后可浏览文件。")}</span>
      </div>
    );
  }
  if (!filesReadable) {
    return (
      <div className={styles.filesPageEmpty}>
        <FileText size={24} aria-hidden="true" />
        <span>{text("This project's files live on its remote machine.", "该项目的文件夹位于远程机器上。")}</span>
      </div>
    );
  }

  return (
    <div className={styles.filesPage}>
      <FileTree projectId={project.id} central />
    </div>
  );
}
