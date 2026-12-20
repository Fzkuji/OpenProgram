/** A folder an application can open on; `bindings`, the ones it was opened on before, newest first. */
export interface LaunchProject { id: string; name: string; path: string }
export interface LaunchContext { projects: LaunchProject[]; bindings: string[] }

/** The project an application opens on without asking: the open chat's, or the
 *  only one it was ever opened on. Applications run on this computer, so a
 *  chat on another one has none here (routes/catalog/applications.py). */
export function projectToOpenOn(current: string | undefined, { projects, bindings }: LaunchContext): string | null {
  if (current && projects.some((project) => project.id === current)) return current;
  return bindings.length === 1 ? bindings[0] : null;
}
