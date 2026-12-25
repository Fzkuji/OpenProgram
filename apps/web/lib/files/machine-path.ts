// A file a turn changed on a WSL distribution or an SSH host is recorded with
// its machine: `machine://<id>/<absolute path there>`. Plain TypeScript so
// tests load it.

/** The path of a recorded file as its machine names it. Any other path stays as it is. */
export function pathOnItsMachine(path: string): string {
  return path.replace(/^machine:\/\/[^/]+(?=\/)/, "");
}
