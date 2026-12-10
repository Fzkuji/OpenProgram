"use client";
/**
 * Export an application as software of its own (programs export,
 * openprogram/programs/_host/ui/export.py): choose a folder, export,
 * then show the result in the file manager.
 */
import { useEffect, useRef, useState } from "react";
import { applicationRequest } from "@/lib/net/applications";
import { useTranslation } from "@/lib/i18n";
import { Button } from "@/components/ui/button";
import { Input } from "@/components/ui/input";
import { Dialog, DialogContent, DialogDescription, DialogFooter, DialogHeader, DialogTitle } from "@/components/ui/dialog";
import { FolderOpenIcon } from "@/components/animated-icons";
import { ApplicationIcon } from "./application-icon";
import type { ApplicationRow } from "./application-rows";
import styles from "./applications-page.module.css";

/** Only a package that needs neither the App's composer nor its projects runs on its own. */
export function exportable(row: ApplicationRow): boolean {
  return Boolean(row.definition) && row.scope === "global" && !row.definition?.capabilities?.includes("chat");
}

interface Exported { path: string; size: number }

const isMac = () => typeof navigator !== "undefined" && /Mac/i.test(navigator.userAgent);
const defaultExportFolder = () => (isMac() ? "~/Applications" : "~/Downloads");

/** The drawn icon as the PNG a macOS icon takes: 1024 px, the tile inside the standard margin. */
async function iconPng(svg: SVGSVGElement | null | undefined): Promise<string | undefined> {
  if (!svg) return undefined;
  const source = new XMLSerializer().serializeToString(svg);
  const image = new Image();
  image.src = `data:image/svg+xml;charset=utf-8,${encodeURIComponent(source)}`;
  await image.decode();
  const canvas = document.createElement("canvas");
  canvas.width = canvas.height = 1024;
  canvas.getContext("2d")?.drawImage(image, 100, 100, 824, 824);
  return canvas.toDataURL("image/png");
}

export function ExportDialog({ row, onClose, pickFolder }: {
  row: ApplicationRow | null;
  onClose: () => void;
  pickFolder: () => Promise<string | null | undefined>;
}) {
  const { text } = useTranslation();
  const [folder, setFolder] = useState(defaultExportFolder);
  const [busy, setBusy] = useState(false);
  const [error, setError] = useState("");
  const [done, setDone] = useState<Exported | null>(null);
  const drawn = useRef<HTMLDivElement>(null);
  useEffect(() => {
    if (row) {
      setFolder(prev => prev || defaultExportFolder());
      setBusy(false);
      setError("");
      setDone(null);
    }
  }, [row]);
  if (!row) return null;
  const mac = isMac();
  const presets = mac
    ? [
        { path: "~/Applications", label: text("Applications folder", "Applications 文件夹") },
        { path: "~/Downloads", label: text("Downloads", "下载文件夹") },
      ]
    : [{ path: "~/Downloads", label: text("Downloads", "下载文件夹") }];
  const file = mac ? `${row.title}.app` : row.title;
  const name = done ? done.path.split(/[\\/]/).pop() ?? file : file;
  const where = done ? done.path.slice(0, done.path.length - name.length - 1) : "";

  async function run() {
    setBusy(true); setError("");
    try {
      const icon = await iconPng(drawn.current?.querySelector("svg")).catch(() => undefined);
      setDone(await applicationRequest<Exported>(`/api/applications/${encodeURIComponent(row!.id)}/export`, "POST", { output: folder.trim(), icon }));
    } catch (reason) {
      setError(reason instanceof Error ? reason.message : String(reason));
    } finally {
      setBusy(false);
    }
  }
  async function reveal() {
    try { await applicationRequest("/api/applications/exports/reveal", "POST", { path: done?.path }); onClose(); }
    catch (reason) { setError(reason instanceof Error ? reason.message : String(reason)); }
  }
  async function openApp() {
    try { await applicationRequest("/api/applications/exports/open", "POST", { path: done?.path }); onClose(); }
    catch (reason) { setError(reason instanceof Error ? reason.message : String(reason)); }
  }
  async function browse() {
    try { const selected = await pickFolder(); if (selected) setFolder(selected); }
    catch (reason) { setError(String(reason)); }
  }

  return (
    <Dialog open onOpenChange={next => { if (!next && !busy) onClose(); }}>
      <DialogContent className="sm:max-w-[520px]">
        <div ref={drawn} hidden><ApplicationIcon icon={row.icon} id={row.id} size={1024} /></div>
        {done ? (
          <div className="grid gap-[10px]">
            <DialogHeader>
              <DialogTitle>{text(`Installed ${row.title}`, `已生成 ${row.title}`)}</DialogTitle>
              <DialogDescription>{text(
                `${name} (${Math.round(done.size / 1e6)} MB) is saved in ${where}. Open it directly or reveal it in Finder.`,
                `${name}（${Math.round(done.size / 1e6)} MB）已保存到 ${where}，可直接打开或定位文件。`)}</DialogDescription>
            </DialogHeader>
            {error && <p role="alert" className={styles.dialogError}>{error}</p>}
            <DialogFooter>
              <Button type="button" variant="elevated" onClick={onClose}>{text("Done", "完成")}</Button>
              <Button type="button" variant="elevated" onClick={() => void reveal()}>
                {mac ? text("Show in Finder", "在访达中显示") : text("Show in file manager", "在文件管理器中显示")}
              </Button>
              <Button type="button" onClick={() => void openApp()}>
                {text("Open App", "打开应用")}
              </Button>
            </DialogFooter>
          </div>
        ) : (
          <form className="grid gap-[10px]" onSubmit={event => { event.preventDefault(); void run(); }}>
            <DialogHeader>
              <DialogTitle>{text(`Install ${row.title} as Desktop App`, `将 ${row.title} 安装为桌面应用`)}</DialogTitle>
              <DialogDescription>{text(
                "Packages this OpenProgram Application SDK bundle as a standalone desktop app that opens on its own, reusing this computer's model and voice settings with no keys or session data embedded.",
                "通过 OpenProgram 应用 SDK 打包为可独立启动的桌面应用：无需打开主窗口即可使用，自动沿用本机模型与语音设置，且不包含密钥与会话数据。")}</DialogDescription>
            </DialogHeader>
            <label className={styles.fieldLabel} htmlFor="application-export-folder">{text("Install to", "安装位置")}</label>
            <div className={`${styles.directory} flex gap-[8px]`}>
              <Input id="application-export-folder" className="flex-1 max-[760px]:flex-none" value={folder}
                onChange={event => setFolder(event.target.value)} required disabled={busy} />
              <Button type="button" variant="elevated" disabled={busy} onClick={() => void browse()}>
                <FolderOpenIcon size={16} aria-hidden />{text("Browse", "浏览")}
              </Button>
            </div>
            <div className="flex flex-wrap items-center gap-[6px]">
              {presets.map(preset => {
                const active = folder.trim() === preset.path;
                return (
                  <button
                    key={preset.path}
                    type="button"
                    disabled={busy}
                    onClick={() => setFolder(preset.path)}
                    className="cursor-pointer rounded-sm border px-[8px] py-[2px] text-[length:var(--fs-xs)] transition-colors"
                    style={{
                      borderColor: active ? "var(--accent-blue)" : "var(--border)",
                      background: active ? "color-mix(in srgb, var(--accent-blue) 12%, transparent)" : "var(--bg-secondary)",
                      color: active ? "var(--text-primary)" : "var(--text-muted)",
                    }}
                  >
                    {preset.label} ({preset.path})
                  </button>
                );
              })}
            </div>
            <p className={styles.exportNote}>{busy
              ? text("Packaging the Application SDK runtime; this takes about half a minute", "正在打包 Application SDK 运行时，大约半分钟")
              : file}</p>
            {error && <p role="alert" className={styles.dialogError}>{error}</p>}
            <DialogFooter>
              <Button type="button" variant="elevated" disabled={busy} onClick={onClose}>{text("Cancel", "取消")}</Button>
              <Button type="submit" disabled={busy || !folder.trim()}>{busy ? text("Installing…", "正在打包…") : text("Install App", "安装应用")}</Button>
            </DialogFooter>
          </form>
        )}
      </DialogContent>
    </Dialog>
  );
}
