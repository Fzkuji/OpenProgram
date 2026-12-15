/** What a 3D file is, decided without three.js so the file viewer's
 *  format table and tests can ask it cheaply. A mesh is drawn with
 *  three.js loaders; a Gaussian splat (3DGS) with Spark. */

export type ModelLoader = "gltf" | "obj" | "stl" | "ply" | "fbx" | "3mf" | "splat";
export type SplatFormat = "ply" | "spz" | "splat" | "ksplat" | "pcsogszip";

const MESH_LOADERS: Record<string, ModelLoader> = {
  glb: "gltf", gltf: "gltf", obj: "obj", stl: "stl", ply: "ply", fbx: "fbx", "3mf": "3mf",
};
const SPLAT_FORMATS: Record<string, SplatFormat> = {
  spz: "spz", splat: "splat", ksplat: "ksplat", sog: "pcsogszip",
};

export const MODEL_EXTENSIONS: ReadonlySet<string> = new Set([...Object.keys(MESH_LOADERS), ...Object.keys(SPLAT_FORMATS)]);

export function modelLoader(ext: string): ModelLoader | null {
  const key = ext.toLowerCase();
  if (SPLAT_FORMATS[key]) return "splat";
  return MESH_LOADERS[key] ?? null;
}

export function splatFormat(ext: string): SplatFormat | null {
  const key = ext.toLowerCase();
  return key === "ply" ? "ply" : SPLAT_FORMATS[key] ?? null;
}

/** The ASCII header of a PLY file, up to and including `end_header`, or
 *  null when the bytes are not a PLY file. */
export function plyHeader(bytes: Uint8Array): string | null {
  const limit = Math.min(bytes.length, 64 * 1024);
  const head = new TextDecoder("latin1").decode(bytes.subarray(0, limit));
  if (!head.startsWith("ply")) return null;
  const end = head.indexOf("end_header");
  return end < 0 ? null : head.slice(0, end + "end_header".length);
}

/** A 3DGS PLY stores per-vertex Gaussians: spherical-harmonic colour
 *  (f_dc_*), scale and rotation. A plain point cloud or mesh has none. */
export function isGaussianPlyHeader(header: string): boolean {
  const props = new Set(
    header.split(/\r?\n/).map((line) => line.trim().split(/\s+/))
      .filter((words) => words[0] === "property").map((words) => words[words.length - 1]),
  );
  return props.has("f_dc_0") && props.has("scale_0") && props.has("rot_0");
}

/** A path next to `path`, for files a model names relatively (a glTF's
 *  .bin and textures). Absolute and data URIs are left alone; `..` is
 *  resolved but never climbs above the project root. */
export function siblingPath(path: string, relative: string): string | null {
  if (/^[a-z][a-z0-9+.-]*:/i.test(relative) || relative.startsWith("//")) return null;
  let decoded = relative;
  try { decoded = decodeURIComponent(relative); } catch { /* keep as written */ }
  const parts = path.replace(/\\/g, "/").split("/").slice(0, -1);
  for (const part of decoded.replace(/\\/g, "/").split("/")) {
    if (part === "" || part === ".") continue;
    if (part === "..") { if (parts.length === 0) return null; parts.pop(); }
    else parts.push(part);
  }
  return parts.join("/");
}
