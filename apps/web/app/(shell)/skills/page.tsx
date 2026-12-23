"use client";

import dynamic from "next/dynamic";
import { usePathname } from "next/navigation";
import { capabilitiesPage } from "@/lib/abilities/page-code";

const CapabilitiesPage = dynamic(capabilitiesPage, { ssr: false });
const SkillDetailPage = dynamic(
  () => import("@/components/skills/skill-detail-page").then((m) => m.SkillDetailPage),
  { ssr: false },
);

// Static export has no dynamic segments: /skills/<name> is served by the
// worker's SPA fallback with this page's HTML, and the sub-path is
// resolved client-side from the pathname.
export default function Page() {
  const pathname = usePathname() || "";
  const m = pathname.match(/^\/skills\/(.+?)\/?$/);
  if (m) {
    // A project's skill names its project: /skills/<name>?project_id=…&source=project
    const query = new URLSearchParams(window.location.search);
    return (
      <SkillDetailPage
        name={m[1].split("/").map(decodeURIComponent).join("/")}
        projectId={query.get("project_id") ?? ""}
        source={query.get("source") ?? ""}
      />
    );
  }
  return <CapabilitiesPage />;
}
