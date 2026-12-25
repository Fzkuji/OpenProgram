"use client";

/**
 * Show once: the person does the task in the App's browser while it is
 * recorded, and a new chat turns the recording into a routine. It needs the
 * desktop App, whose web tabs are the ones recorded, and the built-in
 * application Workflow Recording; without either there is no button.
 */
import { useEffect, useState } from "react";
import { CircleDot, Square } from "lucide-react";

import { RecordSetupFields, useRecordSetup } from "@/components/chat/recording/record-dialog";
import { Button } from "@/components/ui/button";
import {
  Dialog, DialogContent, DialogDescription, DialogFooter, DialogHeader, DialogTitle,
} from "@/components/ui/dialog";
import { Input } from "@/components/ui/input";
import { Label } from "@/components/ui/label";
import { useTranslation } from "@/lib/i18n";
import { listenForRecordingResults, stopRecording, useRecordingStore } from "@/lib/recording/recording-store";
import { useShowOnceAvailable } from "@/lib/recording/use-recording-available";
import { useRoutines } from "@/lib/routines/routines";
import { useCenterTabs } from "@/lib/tabs/center-tabs-store";
import { openNewChat } from "@/lib/tabs/navigation/open-session";

/** An address as it was typed, with https:// where it names no scheme, http:// for this computer; empty when it is none. */
export function startAddress(typed: string): string {
  const text = typed.trim();
  if (!text) return "";
  try {
    const scheme = /^(localhost|127\.\d+\.\d+\.\d+|\[::1\])(:|\/|$)/i.test(text) ? "http" : "https";
    const url = new URL(/^[a-z][a-z\d+.-]*:\/\//i.test(text) ? text : `${scheme}://${text}`);
    return url.protocol === "https:" || url.protocol === "http:" ? url.href : "";
  } catch {
    return "";
  }
}

function ShowOnceDialog({ onClose }: { onClose: () => void }) {
  const { text } = useTranslation();
  const [address, setAddress] = useState("");
  const url = startAddress(address);
  const setup = useRecordSetup("focused", onClose, onClose, () => {
    const chat = openNewChat({ fresh: true });
    if (url) useCenterTabs.getState().openWebTab(url);
    return chat;
  });
  return (
    <Dialog open onOpenChange={(open) => { if (!open && !setup.busy) onClose(); }}>
      <DialogContent className="flex max-h-[86vh] flex-col overflow-hidden sm:max-w-[440px]">
        <DialogHeader>
          <DialogTitle>{text("Show a task once", "演示一遍")}</DialogTitle>
          <DialogDescription>
            {text(
              "Do the task in the App's browser. Stop with the recording bar; a new chat then turns what you did into a routine and asks about anything unclear.",
              "在 App 的浏览器里把这件事做一遍，用录制条停止。随后一个新对话会把你的操作写成 routine，不清楚的地方会先问你。",
            )}
          </DialogDescription>
        </DialogHeader>
        <form className="flex min-h-0 flex-1 flex-col gap-4" onSubmit={(event) => { event.preventDefault(); void setup.start(); }}>
          <div className="flex min-h-0 flex-1 flex-col gap-4 overflow-y-auto px-0.5 pr-1">
            <div className="flex flex-col gap-1.5">
              <Label htmlFor="show-once-address">{text("Page to start on", "起始页面")}</Label>
              <Input id="show-once-address" autoFocus inputMode="url" value={address} disabled={setup.busy}
                aria-invalid={Boolean(address.trim()) && !url} placeholder="https://"
                onChange={(event) => setAddress(event.target.value)} />
              <p className="text-fs-xs text-text-muted">
                {text("Leave it empty to start in a web tab you have open or open next.", "留空则从已打开或接下来打开的网页标签开始。")}
              </p>
            </div>
            <RecordSetupFields setup={setup} />
          </div>
          <DialogFooter>
            <Button type="button" variant="elevated" disabled={setup.busy} onClick={onClose}>{text("Cancel", "取消")}</Button>
            <Button type="submit" disabled={setup.busy || (Boolean(address.trim()) && !url)}>
              {setup.busy ? text("Starting…", "正在开始…") : text("Start recording", "开始录制")}
            </Button>
          </DialogFooter>
        </form>
      </DialogContent>
    </Dialog>
  );
}

export function ShowOnceButton() {
  const { text } = useTranslation();
  const available = useShowOnceAvailable();
  const active = useRecordingStore((state) => state.active);
  const asked = useRoutines((state) => state.showOnce);
  const setAsked = useRoutines((state) => state.setShowOnce);
  const [open, setOpen] = useState(false);
  useEffect(() => { if (available) listenForRecordingResults(); }, [available]);
  const due = asked && available;
  const [followed, setFollowed] = useState(false);
  if (followed !== due) {
    setFollowed(due);
    if (due && !active) setOpen(true);
  }
  useEffect(() => { if (due) setAsked(false); }, [due, setAsked]);
  if (!available) return null;
  return (
    <>
      <Button type="button" variant="elevated" onClick={() => (active ? stopRecording() : setOpen(true))}>
        {active ? <Square aria-hidden /> : <CircleDot aria-hidden />}
        {active ? text("Stop recording", "停止录制") : text("Show a task once…", "演示一遍…")}
      </Button>
      {open ? <ShowOnceDialog onClose={() => setOpen(false)} /> : null}
    </>
  );
}
