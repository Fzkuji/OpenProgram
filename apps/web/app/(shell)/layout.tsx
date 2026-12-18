"use client";

import dynamic from "next/dynamic";

const AppShell = dynamic(
  // Named for the bundler: scripts/runtime/shared-layers.mjs.
  () => import(/* webpackChunkName: "app-shell" */ "@/components/app-shell").then((m) => m.loadAppShell()),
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
