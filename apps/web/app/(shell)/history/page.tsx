"use client";

import dynamic from "next/dynamic";
import { historyPage } from "@/lib/abilities/page-code";

const HistoryPage = dynamic(historyPage, { ssr: false });

export default function Page() {
  return <HistoryPage />;
}
