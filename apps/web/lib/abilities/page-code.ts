/**
 * The code of the pages a route loads lazily, asked for in one place: by the
 * route when it opens and by the read-ahead before that (page-prefetch.ts).
 * The bundler picks the files of an import() by what the module around it is
 * sure to have, so the same page asked for in the shell and in the route
 * would be two sets of files, and the click would fetch the second. The shell
 * layout imports this module, so there is one of it and one set.
 */
export const applicationsPage = () => import("@/components/applications/applications-page").then((m) => m.ApplicationsPage);
export const capabilitiesPage = () => import("@/components/capabilities/capabilities-page").then((m) => m.CapabilitiesPage);
export const researchPage = () => import("@/components/research/research-page").then((m) => m.ResearchPage);
export const historyPage = () => import("@/components/history/history-page").then((m) => m.HistoryPage);
export const tasksPage = () => import("@/components/tasks/tasks-page").then((m) => m.TasksPage);
