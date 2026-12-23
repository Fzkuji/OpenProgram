"use client";

/**
 * What a touch phone shows in place of the desktop window
 * (components/app-shell.tsx): the phone app over the same running app
 * (components/app-core.tsx), so routing, the socket and the stores behave as
 * on the desktop. It loads none of the desktop window's code.
 */
import type { ReactNode } from "react";

import { AppNotices, useAppCore } from "@/components/app-core";
import { PhoneShell } from "@/components/layout/phone-shell";
import { PhoneApp } from "./phone-app";

export function PhoneRoot({ children }: { children: ReactNode }) {
  useAppCore();
  return (
    <>
      <PhoneApp>{children}</PhoneApp>
      <PhoneShell drawers={false} />
      <AppNotices />
    </>
  );
}
