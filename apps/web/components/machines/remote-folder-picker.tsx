"use client";

import {
  type FormEvent,
  type ReactNode,
  useCallback,
  useEffect,
  useRef,
  useState,
} from "react";

import { SolarIcon } from "@/components/solar-icons";
import { Button } from "@/components/ui/button";
import {
  Dialog,
  DialogContent,
  DialogDescription,
  DialogFooter,
  DialogHeader,
  DialogTitle,
} from "@/components/ui/dialog";
import { Input } from "@/components/ui/input";
import { itemCls } from "@/components/ui/menu/menu-styles";
import { Spinner } from "@/components/ui/spinner";
import { useTranslation } from "@/lib/i18n";
import { wsRequest } from "@/lib/net/ws/ws-request";
import type { MachineInfo } from "@/lib/machines/store";
import { cn } from "@/lib/utils";

interface FolderReply {
  ok: boolean;
  path?: string;
  parent?: string | null;
  folders?: string[];
  error?: string;
}

const LIST_WAIT_MS = 30_000;

function listFolder(machineId: string, path: string): Promise<FolderReply | null> {
  return wsRequest<FolderReply>(
    "list_machine_folder", { machine_id: machineId, path }, "machine_folder",
    { requestId: true }, LIST_WAIT_MS,
  );
}

interface Pending {
  machine: MachineInfo;
  resolve(path: string | null): void;
}

/** Choose a folder on a machine that keeps its own files (an SSH host).
 *  The folder is browsed through the machine's shell (`list_machine_folder`):
 *  it opens at `start`, else where the machine's remote folder setting says, each subfolder
 *  steps in, and the path can be typed. "Open folder" answers the folder as
 *  the machine names it. */
export function useRemoteFolderPicker(): {
  pickRemoteFolder(machine: MachineInfo, start?: string): Promise<string | null>;
  remoteFolderDialog: ReactNode;
  remoteOpen: boolean;
} {
  const { text } = useTranslation();
  const pending = useRef<Pending | null>(null);
  const [machine, setMachine] = useState<MachineInfo | null>(null);
  const [typed, setTyped] = useState("");
  const [listing, setListing] = useState<FolderReply | null>(null);
  const [problem, setProblem] = useState<string | null>(null);
  const [loading, setLoading] = useState(false);
  const shown = useRef(0);

  const finish = useCallback((path: string | null) => {
    const request = pending.current;
    pending.current = null;
    setMachine(null);
    setListing(null);
    setLoading(false);
    setProblem(null);
    request?.resolve(path);
  }, []);

  useEffect(() => () => {
    pending.current?.resolve(null);
    pending.current = null;
  }, []);

  const show = useCallback(async (target: MachineInfo, path: string): Promise<FolderReply | null> => {
    const ticket = ++shown.current;
    setLoading(true);
    try {
      const reply = await listFolder(target.id, path);
      if (ticket !== shown.current) return null;
      if (reply === null) {
        setProblem(text("The remote machine did not answer in time.", "远程机器响应超时，请稍后重试。"));
        return null;
      }
      if (reply.ok) {
        setListing(reply);
        setTyped(reply.path ?? path);
        setProblem(null);
      }
      return reply;
    } finally {
      if (ticket === shown.current) setLoading(false);
    }
  }, [text]);

  const pickRemoteFolder = useCallback((target: MachineInfo, start = "") => {
    pending.current?.resolve(null);
    return new Promise<string | null>((resolve) => {
      pending.current = { machine: target, resolve };
      setMachine(target);
      setTyped("");
      setListing(null);
      setProblem(null);
      void show(target, start);
    });
  }, [show]);

  async function go(path: string) {
    if (!machine) return;
    const reply = await show(machine, path);
    if (reply && !reply.ok) setProblem(reply.error ?? null);
  }

  async function submit(event: FormEvent<HTMLFormElement>) {
    event.preventDefault();
    if (!machine) return;
    const candidate = typed.trim();
    if (listing?.ok && candidate === listing.path) {
      finish(candidate);
      return;
    }
    const reply = await show(machine, candidate);
    if (reply?.ok && reply.path) finish(reply.path);
    else if (reply) setProblem(reply.error ?? null);
  }

  const name = machine?.name ?? "";
  const remoteFolderDialog = (
    <Dialog open={machine !== null} onOpenChange={(open) => { if (!open) finish(null); }}>
      <DialogContent className="sm:max-w-[560px]">
        <form className="grid gap-4" onSubmit={submit}>
          <DialogHeader>
            <DialogTitle>{text(`Open folder on ${name}`, `打开 ${name} 上的文件夹`)}</DialogTitle>
            <DialogDescription>
              {text(
                `The project's conversations run on ${name}, in this folder.`,
                `这个项目的对话在 ${name} 上的这个文件夹里运行。`,
              )}
            </DialogDescription>
          </DialogHeader>
          <Input
            autoFocus
            value={typed}
            onChange={(event) => setTyped(event.target.value)}
            onKeyDown={(event) => {
              // Tab steps into the typed folder, as a shell completes one.
              if (event.key === "Tab" && typed.trim() && typed.trim() !== listing?.path) {
                event.preventDefault();
                void go(typed.trim());
              }
            }}
            placeholder="/home/user/project"
            className="font-mono"
            aria-invalid={problem ? true : undefined}
            aria-label={text("Folder on the device", "设备上的文件夹")}
          />
          <div className="-mx-1 flex h-[280px] flex-col overflow-y-auto px-1" data-remote-folders="">
            {loading && !listing ? (
              <div className="flex items-center gap-2 px-2 py-3 text-fs-sm text-text-muted" role="status">
                <Spinner />
                <span>{text("Loading folders…", "正在加载文件夹…")}</span>
              </div>
            ) : null}
            {loading && listing ? (
              <div className="flex items-center gap-2 px-2 py-1.5 text-fs-xs text-text-muted" role="status">
                <Spinner />
                <span>{text("Loading folders…", "正在加载文件夹…")}</span>
              </div>
            ) : null}
            <div className={cn("flex flex-col", loading && listing && "pointer-events-none opacity-60")}>
              {listing?.ok && listing.parent ? (
                <button
                  type="button"
                  className={cn(itemCls(false), "w-full border-0 bg-transparent text-left")}
                  onClick={() => void go(listing.parent ?? "/")}
                >
                  <SolarIcon name="folder" size={16} className="opacity-70" aria-hidden="true" />
                  <span className="flex-1 truncate">..</span>
                </button>
              ) : null}
              {(listing?.ok ? listing.folders ?? [] : []).map((folder) => (
                <button
                  key={folder}
                  type="button"
                  className={cn(itemCls(false), "w-full border-0 bg-transparent text-left", folder.startsWith(".") && "text-text-muted")}
                  onClick={() => void go(`${(listing?.path ?? "").replace(/\/$/, "")}/${folder}`)}
                >
                  <SolarIcon name="folder" size={16} className="opacity-70" aria-hidden="true" />
                  <span className="flex-1 truncate">{folder}</span>
                </button>
              ))}
              {!loading && listing?.ok && (listing.folders ?? []).length === 0 ? (
                <div className="px-2 py-3 text-fs-xs text-text-muted">
                  {text("No subfolders", "没有子文件夹")}
                </div>
              ) : null}
            </div>
          </div>
          {problem ? (
            <p className="text-fs-base text-destructive" role="alert">{problem}</p>
          ) : null}
          <DialogFooter>
            <Button type="button" variant="elevated" onClick={() => finish(null)}>
              {text("Cancel", "取消")}
            </Button>
            <Button type="submit" disabled={!typed.trim()}>
              {text("Open folder", "打开文件夹")}
            </Button>
          </DialogFooter>
        </form>
      </DialogContent>
    </Dialog>
  );

  return { pickRemoteFolder, remoteFolderDialog, remoteOpen: machine !== null };
}
