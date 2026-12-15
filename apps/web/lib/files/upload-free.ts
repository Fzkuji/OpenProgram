import { HttpError, jsonFetch } from "@/lib/net/fetch-client";

/** The name to try on attempt `n`: the name itself, then "name 2.ext", … */
export function freeName(name: string, attempt: number): string {
  if (attempt <= 1) return name;
  const dot = name.lastIndexOf(".");
  const stem = dot > 0 ? name.slice(0, dot) : name;
  const suffix = dot > 0 ? name.slice(dot) : "";
  return `${stem} ${attempt}${suffix}`;
}

/** Writes `body` into `folder` of a project under `name`, or the first
 *  free "name N" when that is taken; never replaces a file. Returns the
 *  path written. */
export async function uploadFree(projectId: string, folder: string, name: string, body: Blob): Promise<string> {
  for (let attempt = 1; attempt <= 50; attempt += 1) {
    const path = folder ? `${folder}/${freeName(name, attempt)}` : freeName(name, attempt);
    try {
      await jsonFetch(`/api/files/upload?${new URLSearchParams({ project_id: projectId, path })}`, {
        method: "POST",
        headers: { "Content-Type": "application/octet-stream" },
        body,
      });
      return path;
    } catch (failure) {
      if (!(failure instanceof HttpError && failure.code === "EXISTS")) throw failure;
    }
  }
  throw new Error("too many files with this name");
}
