"use client";

import dynamic from "next/dynamic";
import { tasksPage } from "@/lib/abilities/page-code";

const TasksPage = dynamic(tasksPage, { ssr: false });

export default function Page() {
  return <TasksPage />;
}
