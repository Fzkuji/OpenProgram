"use client";

import type { ReactNode } from "react";
import dynamic from "next/dynamic";
import { DeviceWindow as WindowOf } from "@/components/device-window";
// Here so that the shell and the pages below it share one copy of it.
import "@/lib/abilities/page-code";

// The composer's editor is part of either window. Asked for beside it, its
// 400 KB are a script of their own instead of half of one that has 1 MB.
const editor = () => import("@/components/chat/composer/input/markdown-editor");
async function desktopWindow() {
  const [shell] = await Promise.all([import("@/components/app-shell"), editor()]);
  return shell.loadAppShell();
}
async function phoneWindow() {
  const [phone] = await Promise.all([import("@/components/phone/phone-root"), editor()]);
  return phone.PhoneRoot;
}

function EmptyWindow() {
  return (
    <div className="app">
      <aside id="sidebar" className="sidebar" aria-hidden="true" />
    </div>
  );
}

function DeviceWindow({ children }: { children: ReactNode }) {
  return <WindowOf desktop={desktopWindow} phone={phoneWindow} empty={<EmptyWindow />}>{children}</WindowOf>;
}

// Drawn in the browser only, where the device is known before either window's
// code is asked for.
const Window = dynamic(async () => DeviceWindow, { ssr: false, loading: EmptyWindow });

export default function ShellLayout({ children }: { children: ReactNode }) {
  return <Window>{children}</Window>;
}
