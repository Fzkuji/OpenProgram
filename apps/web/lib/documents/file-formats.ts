/** Capabilities describe supported operations, never evidence of a valid file. */
export type FilePreviewKind = "text" | "image" | "layered-image" | "pdf" | "audio" | "video" | "office" | "model3d" | "download";
export type OfficeDocumentFormat = "docx" | "pptx" | "xlsx" | "odt" | "odp" | "ods";
export interface OfficeCapability { format: OfficeDocumentFormat; editable: boolean; conversionRequired: boolean; }
const textExtensions = new Set([
  "txt", "md", "mdx", "markdown", "json", "jsonl", "ndjson", "yaml", "yml", "toml", "ini", "cfg", "conf",
  "csv", "tsv", "js", "jsx", "mjs", "cjs", "ts", "tsx", "py", "rb", "go", "rs", "java", "kt", "swift",
  "c", "h", "cpp", "hpp", "cs", "sh", "bash", "zsh", "fish", "bat", "ps1", "css", "scss", "less",
  "html", "htm", "xml", "sql", "log", "tex", "bib", "sty", "cls", "r", "rmd", "vue", "svelte", "astro",
  "php", "lua", "dart", "scala", "ex", "exs", "erl", "clj", "cljs", "hs", "ml", "fs", "zig", "nim",
  "proto", "graphql", "gql", "tf", "hcl", "nix", "env", "diff", "patch", "mmd", "mermaid", "ipynb",
  "cmake", "gradle", "properties", "awk", "sed", "pl", "pm", "sol", "wgsl", "glsl", "canvas",
]);
const textBasenames = new Set([
  "Dockerfile", "Makefile", "LICENSE", "README", ".gitignore", ".env", ".env.local", ".env.example",
  ".dockerignore", ".editorconfig", ".npmrc", ".prettierrc", ".eslintrc", "CMakeLists.txt",
  "Gemfile", "Rakefile", "Procfile", "Justfile", "NOTICE", "CHANGELOG", "AUTHORS",
]);
const knownBinaryExtensions = new Set([
  "exe", "dll", "so", "dylib", "bin", "wasm", "o", "a", "lib", "class", "pyc", "pyo", "jar", "war",
  "dmg", "pkg", "deb", "rpm", "iso", "img", "msi", "app",
  "ttf", "otf", "woff", "woff2", "eot",
  "sqlite", "sqlite3", "db", "db-wal", "db-shm", "mdb", "parquet", "arrow", "feather",
  "npy", "npz", "pt", "pth", "ckpt", "safetensors", "onnx", "h5", "hdf5", "pkl", "pickle",
  "7z", "rar", "gz", "bz2", "xz", "zst", "lz4", "cab", "swf", "fla", "blend", "fbx", "glb", "gltf",
]);
export const IMAGE_EXTENSIONS = new Set(["png", "jpg", "jpeg", "gif", "webp", "svg", "ico", "bmp", "avif"]);
const audioExtensions = new Set(["mp3", "wav", "ogg", "oga", "opus", "m4a", "aac", "flac"]);
const videoExtensions = new Set(["mp4", "m4v", "webm", "mov", "ogv"]);
/** Kept in step with lib/model3d/model-formats.ts (a test checks it). */
const modelExtensions = new Set(["glb", "gltf", "obj", "stl", "ply", "fbx", "3mf", "spz", "splat", "ksplat", "sog"]);
const officeExtensions = new Set(["docx", "pptx", "xlsx", "odt", "odp", "ods"]);
const legacyOfficeExtensions = new Set(["doc", "ppt", "xls"]);
/** Shown by their content alone, without the editor: files with macros, templates, slide shows, RTF, WPS Office. */
const contentOnlyOfficeExtensions = new Set([
  "docm", "dotx", "dotm", "xlsm", "xltx", "xltm", "xlsb", "pptm", "potx", "potm", "ppsx", "ppsm", "pps",
  "ott", "ots", "otp", "rtf", "wps", "et", "dps",
]);
export function fileExtension(path: string): string {
  const name = path.replace(/\\/g, "/").split("/").pop() ?? "";
  const dot = name.lastIndexOf(".");
  return dot > 0 ? name.slice(dot + 1).toLowerCase() : "";
}
export function fileCapabilities(path: string): { preview: FilePreviewKind; textEditable: boolean } {
  const ext = fileExtension(path);
  const name = path.replace(/\\/g, "/").split("/").pop() ?? "";
  let preview: FilePreviewKind = "download";
  if (textExtensions.has(ext) || textBasenames.has(name)) preview = "text";
  else if (IMAGE_EXTENSIONS.has(ext)) preview = "image";
  else if (["psd", "tif", "tiff"].includes(ext)) preview = "layered-image";
  else if (ext === "pdf") preview = "pdf";
  else if (audioExtensions.has(ext)) preview = "audio";
  else if (videoExtensions.has(ext)) preview = "video";
  else if (officeExtensions.has(ext) || legacyOfficeExtensions.has(ext) || contentOnlyOfficeExtensions.has(ext)) preview = "office";
  else if (modelExtensions.has(ext)) preview = "model3d";
  return { preview, textEditable: preview === "text" };
}

export function isMarkdownPath(path: string): boolean {
  return ["md", "markdown", "mdx"].includes(fileExtension(path));
}

export function isSvgPath(path: string): boolean {
  return fileExtension(path) === "svg";
}

export function isTabularPath(path: string): boolean {
  return ["csv", "tsv"].includes(fileExtension(path));
}

export function isStructuredDataPath(path: string): boolean {
  return ["json", "jsonl", "ndjson", "yaml", "yml"].includes(fileExtension(path));
}

export function isNotebookPath(path: string): boolean {
  return fileExtension(path) === "ipynb";
}

export function isMermaidPath(path: string): boolean {
  return ["mmd", "mermaid"].includes(fileExtension(path));
}

export function isLatexPath(path: string): boolean {
  return fileExtension(path) === "tex";
}

/** A workbench (工作台) is a JSON Canvas file, as Obsidian names them. */
export function isWorkbenchPath(path: string): boolean {
  return fileExtension(path) === "canvas";
}

export function isDiffPath(path: string): boolean {
  return ["diff", "patch"].includes(fileExtension(path));
}

export function isRasterEditablePath(path: string): boolean {
  return ["png", "jpg", "jpeg", "webp"].includes(fileExtension(path));
}

export function isKnownBinaryExtension(ext: string): boolean {
  return knownBinaryExtensions.has(ext.toLowerCase());
}

/** Check whether a leading byte sample is valid UTF-8 text without NUL bytes. */
export function isUtf8TextBytes(bytes: Uint8Array): boolean {
  if (bytes.length === 0) return true;
  if (bytes.length > 2 * 1024 * 1024) return false;
  const sample = bytes.length > 8192 ? bytes.subarray(0, 8192) : bytes;
  for (let i = 0; i < sample.length; i++) {
    if (sample[i] === 0) return false;
  }
  // If truncated mid-sequence at 8192 bytes, trim trailing incomplete UTF-8 bytes.
  let end = sample.length;
  if (bytes.length >= 8192) {
    let tail = 0;
    while (tail < 4 && end - 1 - tail >= 0 && (sample[end - 1 - tail] & 0xc0) === 0x80) tail++;
    if (end - 1 - tail >= 0 && (sample[end - 1 - tail] & 0xc0) === 0xc0) end = end - 1 - tail;
  }
  try {
    new TextDecoder("utf-8", { fatal: true }).decode(sample.subarray(0, end));
    return true;
  } catch {
    return false;
  }
}

/** What the ONLYOFFICE editor does with a file; null for one it is not asked to open. */
export function officeCapability(path: string): OfficeCapability | null {
  const ext = fileExtension(path);
  if (officeExtensions.has(ext)) return { format: ext as OfficeDocumentFormat, editable: true, conversionRequired: false };
  if (legacyOfficeExtensions.has(ext)) {
    const format = ({ doc: "docx", ppt: "pptx", xls: "xlsx" } as const)[ext as "doc" | "ppt" | "xls"];
    return { format, editable: false, conversionRequired: true };
  }
  return null;
}

export type RichTextFormat = "markdown" | "tabular" | "json" | "notebook" | "mermaid" | "latex" | "diff" | "html" | "workbench";
export type VisualEditorKind = "svg" | "raster" | "pdf" | "office";

export interface FileFormatDescriptor {
  ext: string;
  preview: FilePreviewKind;
  archive: boolean;
  richFormat: RichTextFormat | null;
  textEditable: boolean;
  supportsSplit: boolean;
  inlineEditablePreview: boolean;
  visualEditor: VisualEditorKind | null;
}

const ARCHIVE_SUFFIXES = [".zip", ".tar", ".tar.gz", ".tgz", ".tar.bz2", ".tbz2", ".tar.xz", ".txz"];

/** Single declarative capability descriptor for any file path, unifying preview
 *  dispatch, split-view availability, inline editors, and visual editors. */
export function describeFileFormat(path: string): FileFormatDescriptor {
  const ext = fileExtension(path);
  const lowerName = (path.replace(/\\/g, "/").split("/").pop() ?? "").toLowerCase();
  const archive = ARCHIVE_SUFFIXES.some((suffix) => lowerName.endsWith(suffix));
  const { preview, textEditable } = fileCapabilities(path);

  let richFormat: RichTextFormat | null = null;
  if (isMarkdownPath(path)) richFormat = "markdown";
  else if (isTabularPath(path)) richFormat = "tabular";
  else if (ext === "json" || ext === "jsonl" || ext === "ndjson") richFormat = "json";
  else if (isNotebookPath(path)) richFormat = "notebook";
  else if (isMermaidPath(path)) richFormat = "mermaid";
  else if (isLatexPath(path)) richFormat = "latex";
  else if (isDiffPath(path)) richFormat = "diff";
  else if (ext === "html" || ext === "htm") richFormat = "html";
  else if (isWorkbenchPath(path)) richFormat = "workbench";

  let visualEditor: VisualEditorKind | null = null;
  if (isSvgPath(path)) visualEditor = "svg";
  else if (isRasterEditablePath(path)) visualEditor = "raster";
  else if (preview === "pdf") visualEditor = "pdf";
  else if (preview === "office") visualEditor = "office";

  return {
    ext,
    preview,
    archive,
    richFormat,
    textEditable,
    supportsSplit: richFormat !== null,
    inlineEditablePreview: richFormat === "tabular" || ext === "json",
    visualEditor,
  };
}
