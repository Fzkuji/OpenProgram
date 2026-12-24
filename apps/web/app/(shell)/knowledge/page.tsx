"use client";

import dynamic from "next/dynamic";
import { capabilitiesPage } from "@/lib/abilities/page-code";

const CapabilitiesPage = dynamic(capabilitiesPage, { ssr: false });

export default function Page() {
  return <CapabilitiesPage />;
}
