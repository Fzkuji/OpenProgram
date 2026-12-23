"use client";

import dynamic from "next/dynamic";
// Here so that the shell and the pages below it share one copy of it.
import "@/lib/abilities/page-code";

const AppShell = dynamic(
  async () => {
    // The composer's editor is part of the shell. Asked for beside it, its
    // 400 KB are a script of their own instead of half of one that has 1 MB.
    const [shell] = await Promise.all([
      import("@/components/app-shell"),
      import("@/components/chat/composer/input/markdown-editor"),
    ]);
    return shell.loadAppShell();
  },
  {
    ssr: false,
    loading: () => (
      <div className="app">
        <aside id="sidebar" className="sidebar" aria-hidden="true" />
      </div>
    ),
  },
);

export default function ShellLayout({
  children,
}: {
  children: React.ReactNode;
}) {
  return <AppShell>{children}</AppShell>;
}
