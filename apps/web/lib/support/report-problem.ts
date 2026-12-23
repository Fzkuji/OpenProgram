/**
 * A problem report: the App makes the diagnostic file and fills in the
 * GitHub form; the person reads both and submits the form themselves.
 * Nothing is sent from here.
 */
import { create } from "zustand";

/** What /api/diagnostics/report answers. */
export interface ReportFacts {
  issue_url: string;
  version: string;
  /** Operating system, Python and processor. */
  environment: string;
  file_name: string;
}

export const REPORT_FACTS_URL = "/api/diagnostics/report";
export const DIAGNOSTICS_URL = "/api/diagnostics/bundle";

export const useReportProblem = create<{ open: boolean }>(() => ({ open: false }));

export function openReportProblem(): void {
  useReportProblem.setState({ open: true });
}

export function closeReportProblem(): void {
  useReportProblem.setState({ open: false });
}

/** GitHub refuses an address over 8 KB, and each Chinese character takes nine bytes of one. */
const MAX_ADDRESS = 7500;

/** The address that opens the bug form (.github/ISSUE_TEMPLATE/bug.yml) with
 *  its fields filled in. A description too long for an address is cut. */
export function issueAddress(facts: ReportFacts, what: string, surface: string): string {
  const address = (problem: string) => `${facts.issue_url}?${new URLSearchParams({
    template: "bug.yml",
    version: facts.version,
    environment: `${facts.environment}, ${surface}`,
    ...(problem ? { problem } : {}),
  })}`;
  const characters = [...what.trim()];
  if (address(characters.join("")).length <= MAX_ADDRESS) return address(characters.join(""));
  let fits = 0;
  let over = characters.length;
  while (over - fits > 1) {
    const middle = (fits + over) >> 1;
    if (address(`${characters.slice(0, middle).join("")}…`).length <= MAX_ADDRESS) fits = middle;
    else over = middle;
  }
  return address(`${characters.slice(0, fits).join("")}…`);
}
