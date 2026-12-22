"use client";

import {
  type FormEvent,
  type ReactNode,
  useCallback,
  useEffect,
  useId,
  useRef,
  useState,
} from "react";

import { Button } from "@/components/ui/button";
import {
  Dialog,
  DialogContent,
  DialogDescription,
  DialogFooter,
  DialogHeader,
  DialogTitle,
} from "@/components/ui/dialog";
import { Field, FieldError, FieldLabel } from "@/components/ui/field";
import { Input } from "@/components/ui/input";
import {
  requestNativeFolder,
  validateManualFolder,
} from "@/lib/projects/folder-picker";
import { useTranslation } from "@/lib/i18n";

interface PendingManualPath {
  resolve(path: string | null): void;
}

/** Native folder selection with a server-path fallback for headless hosts. */
export function useFolderPicker(): {
  pickFolder(start?: string): Promise<string | null>;
  folderPickerDialog: ReactNode;
  manualOpen: boolean;
} {
  const { text } = useTranslation();
  const inputId = useId();
  const errorId = `${inputId}-error`;
  const pending = useRef<PendingManualPath | null>(null);
  const requestSeq = useRef(0);
  const [manualOpen, setManualOpen] = useState(false);
  const [manualPath, setManualPath] = useState("");
  const [manualError, setManualError] = useState<string | null>(null);
  const [validating, setValidating] = useState(false);

  const finishManual = useCallback((path: string | null) => {
    requestSeq.current += 1;
    const request = pending.current;
    pending.current = null;
    setManualOpen(false);
    setManualError(null);
    setValidating(false);
    request?.resolve(path);
  }, []);

  useEffect(() => () => {
    requestSeq.current += 1;
    pending.current?.resolve(null);
    pending.current = null;
  }, []);

  const requestManual = useCallback((start: string) => {
    requestSeq.current += 1;
    pending.current?.resolve(null);
    return new Promise<string | null>((resolve) => {
      pending.current = { resolve };
      setManualPath(start);
      setManualError(null);
      setValidating(false);
      setManualOpen(true);
    });
  }, []);

  const pickFolder = useCallback(async (start = "") => {
    const result = await requestNativeFolder(start);
    if (result.path) return result.path;
    if (!result.unsupported) return null;
    return requestManual(start);
  }, [requestManual]);

  async function submitManual(event: FormEvent<HTMLFormElement>) {
    event.preventDefault();
    if (validating) return;
    const candidate = manualPath.trim();
    if (!candidate) {
      setManualError(text("Enter a folder path.", "请输入文件夹路径。"));
      return;
    }
    const seq = ++requestSeq.current;
    setValidating(true);
    setManualError(null);
    try {
      const normalized = await validateManualFolder(candidate);
      if (requestSeq.current !== seq) return;
      finishManual(normalized);
    } catch (error) {
      if (requestSeq.current !== seq) return;
      const detail = error instanceof Error ? error.message : String(error);
      setManualError(
        text(`This folder is not available: ${detail}`, `此文件夹不可用：${detail}`),
      );
      setValidating(false);
    }
  }

  const folderPickerDialog = (
    <Dialog
      open={manualOpen}
      onOpenChange={(open) => {
        if (!open && !validating) finishManual(null);
      }}
    >
      <DialogContent
        className="sm:max-w-[560px]"
        showCloseButton={!validating}
        onEscapeKeyDown={(event) => {
          if (validating) event.preventDefault();
        }}
        onPointerDownOutside={(event) => {
          if (validating) event.preventDefault();
        }}
      >
        <form className="grid gap-4" onSubmit={submitManual}>
          <DialogHeader>
            <DialogTitle>{text("Open folder on server", "打开服务器上的文件夹")}</DialogTitle>
            <DialogDescription>
              {text(
                "This OpenProgram worker has no graphical folder picker. Enter an absolute path on the device running the worker.",
                "这个 OpenProgram worker 没有图形文件夹选择器。请输入运行 worker 的设备上的绝对路径。",
              )}
            </DialogDescription>
          </DialogHeader>
          <Field data-invalid={manualError ? true : undefined}>
            <FieldLabel htmlFor={inputId}>
              {text("Absolute folder path", "文件夹绝对路径")}
            </FieldLabel>
            <Input
              id={inputId}
              type="text"
              autoFocus
              disabled={validating}
              value={manualPath}
              onChange={(event) => {
                setManualPath(event.target.value);
                if (manualError) setManualError(null);
              }}
              placeholder={text("/home/user/project", "/home/user/project")}
              className="font-mono"
              aria-invalid={manualError ? true : undefined}
              aria-describedby={manualError ? errorId : undefined}
            />
            {manualError ? (
              <FieldError id={errorId} className="whitespace-normal break-words [overflow-wrap:anywhere]">
                {manualError}
              </FieldError>
            ) : null}
          </Field>
          <DialogFooter>
            <Button type="button" variant="elevated" disabled={validating} onClick={() => finishManual(null)}>
              {text("Cancel", "取消")}
            </Button>
            <Button type="submit" disabled={validating || !manualPath.trim()}>
              {validating ? text("Checking…", "正在检查…") : text("Open folder", "打开文件夹")}
            </Button>
          </DialogFooter>
        </form>
      </DialogContent>
    </Dialog>
  );

  return { pickFolder, folderPickerDialog, manualOpen };
}
