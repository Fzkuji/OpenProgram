"use client";

/**
 * "Report a problem": the diagnostic file to save and read, and the GitHub
 * form opened with what is known filled in. The person attaches the file and
 * submits the form; the App sends nothing.
 */
import { useState } from "react";
import { Download, ExternalLink } from "lucide-react";

import { Button } from "@/components/ui/button";
import { Dialog, DialogContent, DialogDescription, DialogFooter, DialogHeader, DialogTitle } from "@/components/ui/dialog";
import { Label } from "@/components/ui/label";
import { Spinner } from "@/components/ui/spinner";
import { Textarea } from "@/components/ui/textarea";
import { desktopBridge } from "@/lib/desktop/bridge/bridge-api";
import { showToast } from "@/lib/format-utils/toast";
import { useTranslation } from "@/lib/i18n";
import { errorDetailText } from "@/lib/net/error-text";
import { useSettingsData } from "@/lib/prefs/settings-cache";
import {
  closeReportProblem, DIAGNOSTICS_URL, issueAddress, REPORT_FACTS_URL, type ReportFacts,
} from "@/lib/support/report-problem";

export function ReportProblemDialog() {
  const { text } = useTranslation();
  const facts = useSettingsData<ReportFacts>(REPORT_FACTS_URL);
  const [what, setWhat] = useState("");
  const [making, setMaking] = useState(false);

  async function saveFile() {
    setMaking(true);
    try {
      // Made on request, by the checks of `openprogram doctor`: it takes some seconds.
      const response = await fetch(DIAGNOSTICS_URL);
      if (!response.ok) {
        const body = await response.json().catch(() => ({})) as { error?: unknown; detail?: unknown };
        throw new Error(errorDetailText(body.error || body.detail, `HTTP ${response.status}`));
      }
      const url = URL.createObjectURL(await response.blob());
      const link = document.createElement("a");
      link.href = url;
      link.download = facts?.file_name ?? "openprogram-diagnostics.zip";
      link.click();
      window.setTimeout(() => URL.revokeObjectURL(url), 60_000);
    } catch (error) {
      const reason = error instanceof Error ? error.message : String(error);
      showToast(text(`Could not make the diagnostic file: ${reason}`, `未能生成诊断文件：${reason}`), { tone: "error" });
    }
    setMaking(false);
  }

  function openIssue() {
    if (!facts) return;
    const bridge = desktopBridge();
    const address = issueAddress(facts, what, bridge ? text("desktop App", "桌面 App") : text("browser", "浏览器"));
    // The system browser is where the person is signed in to GitHub.
    if (bridge?.openExternal) bridge.openExternal(address);
    else window.open(address, "_blank", "noopener");
  }

  return (
    <Dialog open onOpenChange={(next) => { if (!next) closeReportProblem(); }}>
      <DialogContent className="sm:max-w-lg">
        <DialogHeader>
          <DialogTitle>{text("Report a problem", "报告问题")}</DialogTitle>
          <DialogDescription>
            {text(
              "GitHub opens with the form filled in. Nothing is sent until you submit it there; the issue is public.",
              "会打开已填好的 GitHub 表单。你在那里提交之前不会发送任何内容；提交后的 Issue 是公开的。",
            )}
          </DialogDescription>
        </DialogHeader>
        <div className="flex flex-col gap-2">
          <Label htmlFor="report-problem-what">{text("What happened?", "发生了什么？")}</Label>
          <Textarea
            id="report-problem-what"
            rows={5}
            className="max-h-60"
            value={what}
            placeholder={text("What you did, what you saw, and what you expected.", "你做了什么、看到了什么、原本期望什么。")}
            onChange={(event) => setWhat(event.target.value)}
          />
        </div>
        <div className="flex flex-col gap-2 text-fs-sm text-text-muted">
          <p>
            {text(
              "Diagnostic file: versions, health checks, settings and the end of the logs. Keys are removed and your home folder is written as ~. Logs can still name projects and files: read it, then attach it to the issue.",
              "诊断文件包含版本、健康检查、设置和日志末尾。密钥已移除，用户主目录写作 ~。日志里仍可能有项目名和文件名，请先查看，再附到 Issue 里。",
            )}
          </p>
          {facts ? <p>{text(`Filled in: OpenProgram ${facts.version}, ${facts.environment}`, `自动填写：OpenProgram ${facts.version}，${facts.environment}`)}</p> : null}
        </div>
        <DialogFooter>
          <Button variant="elevated" disabled={making} onClick={() => void saveFile()}>
            {making ? <Spinner /> : <Download aria-hidden="true" />}
            {making ? text("Making the file…", "正在生成…") : text("Save diagnostic file", "保存诊断文件")}
          </Button>
          <Button disabled={!facts} onClick={openIssue}>
            <ExternalLink aria-hidden="true" />
            {text("Open the GitHub form", "打开 GitHub 表单")}
          </Button>
        </DialogFooter>
      </DialogContent>
    </Dialog>
  );
}
