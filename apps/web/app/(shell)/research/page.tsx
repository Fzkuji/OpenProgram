"use client";

import dynamic from "next/dynamic";
import { researchPage } from "@/lib/abilities/page-code";

const ResearchPage = dynamic(researchPage, { ssr: false });

export default function Page() {
  return <ResearchPage />;
}
