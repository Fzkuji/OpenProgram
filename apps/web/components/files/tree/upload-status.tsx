"use client";

/** The files on their way into this project, below its tree: how far they are,
 *  a way to stop them, and what could not be added with its reason. */
import { useShallow } from "zustand/react/shallow";

import { Button } from "@/components/ui/button";
import { Progress } from "@/components/ui/progress";
import { formatUpdateBytes } from "@/lib/desktop/update-progress";
import { cancelUpload, dismissUpload, retryUpload } from "@/lib/files/uploads";
import { useUploads, type Upload } from "@/lib/files/uploads-state";
import { useTranslation } from "@/lib/i18n";

const SHOWN_FAILURES = 50;
const CARD = "m-[6px] flex flex-none flex-col gap-[6px] rounded-md bg-muted p-[8px] text-fs-xs text-text-muted";
const TITLE = "flex items-center justify-between gap-[8px] text-text-bright";

export function UploadStatus({ projectId }: { projectId: string }) {
  const uploads = useUploads(useShallow((state) => state.items.filter((item) => item.projectId === projectId)));
  return uploads.map((upload) => <UploadCard key={upload.id} upload={upload} />);
}

function UploadCard({ upload }: { upload: Upload }) {
  const { text } = useTranslation();
  const { id, phase, count, done, bytes, sent, failed } = upload;
  const where = upload.folder || text("the project root", "项目根目录");
  if (phase === "failed") {
    return (
      <div className={CARD} role="alert">
        <div className={TITLE}>{text(
          `${failed.length} file${failed.length === 1 ? "" : "s"} could not be added to ${where}`,
          `${failed.length} 个文件未能添加到 ${where}`,
        )}</div>
        <ul className={"max-h-[120px] overflow-y-auto [overflow-wrap:anywhere]"}>
          {failed.slice(0, SHOWN_FAILURES).map(({ path, reason }) => <li key={path}><b className="font-medium text-text-primary">{path}</b> · {reason}</li>)}
          {failed.length > SHOWN_FAILURES ? <li>{text(`and ${failed.length - SHOWN_FAILURES} more`, `以及另外 ${failed.length - SHOWN_FAILURES} 个`)}</li> : null}
        </ul>
        <div className={"flex gap-[6px]"}>
          <Button type="button" size="xs" variant="elevated" onClick={() => retryUpload(id)}>{text("Try again", "重试")}</Button>
          <Button type="button" size="xs" variant="ghost" onClick={() => dismissUpload(id)}>{text("Dismiss", "关闭")}</Button>
        </div>
      </div>
    );
  }
  const share = bytes ? sent / bytes : count ? done / count : 0;
  const state = phase === "checking" ? text("Checking names…", "正在检查名称…")
    : sent >= bytes && done < count ? text("Finishing…", "正在完成…")
      : `${formatUpdateBytes(sent)} / ${formatUpdateBytes(bytes)}`;
  return (
    <div className={CARD} role="status" aria-live="off">
      <div className={TITLE}>
        <span className={"min-w-0 truncate"}>{count === 1
          ? text(`Adding a file to ${where}`, `正在添加文件到 ${where}`)
          : text(`Adding ${count} files to ${where}`, `正在添加 ${count} 个文件到 ${where}`)}</span>
        <Button type="button" size="xs" variant="ghost" onClick={() => cancelUpload(id)}>{text("Cancel", "取消")}</Button>
      </div>
      <Progress value={share * 100} aria-label={text("Upload progress", "上传进度")} />
      <div className={"flex items-center justify-between gap-[8px]"}>
        <span>{state}</span>
        {count > 1 ? <span>{text(`${done} of ${count}`, `${done}/${count}`)}</span> : null}
      </div>
    </div>
  );
}
