"use client";

/**
 * The rule files other agents have in this project (Claude Code, Cursor,
 * Copilot and so on, /api/projects/{id}/rule-files), each with a switch to
 * use it in the project's conversations. They are read where they are, so
 * none is shown when the folder has none.
 */
import { useCallback, useEffect, useRef, useState } from "react";

import { SettingsRow, SettingsSection } from "@/components/settings/settings-ui";
import { Switch } from "@/components/ui/switch";
import { showToast } from "@/lib/format-utils/toast";
import { useTranslation } from "@/lib/i18n";
import { jsonFetch } from "@/lib/net/fetch-client";

interface RuleFile {
  path: string;
  /** The app whose file it is. */
  owner: string;
  globs: string[];
  about: string;
  applies: "always" | "files" | "described";
  used: boolean;
  /** Used, and no longer in the folder. */
  missing: boolean;
}

/** Each project has its own instance, so that an answer for the project shown
 *  before does not become the list of this one. */
export function RuleFilesSection({ projectId }: { projectId: string }) {
  return <ProjectRuleFiles key={projectId} projectId={projectId} />;
}

function ProjectRuleFiles({ projectId }: { projectId: string }) {
  const { text } = useTranslation();
  const [files, setFiles] = useState<RuleFile[]>([]);
  const [busy, setBusy] = useState("");
  // A read sent before a switch was used answers with the state before it.
  const changes = useRef(0);
  const url = `/api/projects/${encodeURIComponent(projectId)}/rule-files`;

  const read = useCallback(() => {
    const at = changes.current;
    jsonFetch<{ files: RuleFile[] }>(url).then((answer) => {
      if (at === changes.current) setFiles(answer.files);
    }, () => { /* The next visit reads again. */ });
  }, [url]);
  useEffect(() => {
    read();
    // An import can switch some on; the folder changes outside OpenProgram.
    window.addEventListener("focus", read);
    return () => window.removeEventListener("focus", read);
  }, [read]);

  async function use(path: string, used: boolean) {
    setBusy(path);
    changes.current += 1;
    try {
      setFiles((await jsonFetch<{ files: RuleFile[] }>(url, { method: "POST", body: JSON.stringify({ path, used }) })).files);
    } catch {
      showToast(text("Couldn't save. Try again.", "保存失败，请重试。"), { tone: "error" });
    } finally { setBusy(""); }
  }

  if (!files.length) return null;
  const describe = (file: RuleFile) => {
    if (file.missing) return text("No longer in the folder.", "文件夹中已没有这个文件。");
    const when = file.applies === "files"
      ? text(`When the agent opens ${file.globs.join(", ")}`, `Agent 打开 ${file.globs.join("、")} 时`)
      : file.applies === "described"
        ? file.about
          ? text(`When it fits the task: ${file.about}`, `与任务相符时：${file.about}`)
          : text("When you name it in a message", "您在消息中指名时")
        : text("In every conversation of this project", "本项目的每个对话");
    return `${file.owner} · ${when}`;
  };
  return (
    <SettingsSection
      title={text("Rule files of other apps", "其他应用的规则文件")}
      description={text(
        "Rules this folder holds for other agents. Switched on, OpenProgram follows them in this project only. The files are not copied or changed.",
        "这个文件夹里为其他 Agent 准备的规则。打开后，OpenProgram 只在本项目中遵循它们。不复制，也不改动这些文件。",
      )}
    >
      {files.map((file) => {
        const id = `rule-file-${file.path}`;
        return (
          <SettingsRow key={file.path} label={file.path} description={describe(file)} htmlFor={id}>
            <Switch id={id} checked={file.used} disabled={busy === file.path} onCheckedChange={(on) => void use(file.path, on)} />
          </SettingsRow>
        );
      })}
    </SettingsSection>
  );
}
