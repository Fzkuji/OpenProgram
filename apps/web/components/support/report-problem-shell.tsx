"use client";

import dynamic from "next/dynamic";

import { useReportProblem } from "@/lib/support/report-problem";

const ReportProblemDialog = dynamic(
  () => import("./report-problem-dialog").then((m) => m.ReportProblemDialog),
  { ssr: false },
);

/** Mounted once by the shell; the dialog's code is read when it opens. */
export function ReportProblem() {
  const open = useReportProblem((s) => s.open);
  return open ? <ReportProblemDialog /> : null;
}
