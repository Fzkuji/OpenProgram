/** Pinned local decoder assets. No runtime CDN or document upload is required.
 *  Written to public/document-assets, or to the directory named as the first
 *  argument: the browser tests prepare their own copy, so runs side by side
 *  never replace the files another one is reading. */
import { createRequire } from "node:module";
import { dirname, join, resolve } from "node:path";
import { fileURLToPath } from "node:url";
import { cpSync, mkdirSync, readFileSync, readdirSync, rmSync, writeFileSync } from "node:fs";
import { createHash } from "node:crypto";
const require = createRequire(import.meta.url);
const source = dirname(require.resolve("pdfjs-dist/package.json"));
const pkg = JSON.parse(readFileSync(join(source, "package.json"), "utf8"));
if (pkg.version !== "6.3.289") throw new Error("PDF asset version does not match the reviewed decoder.");
const output = process.argv[2] ? resolve(process.argv[2]) : fileURLToPath(new URL("../../public/document-assets", import.meta.url));
const target = join(output, "pdfjs");
rmSync(target, { recursive: true, force: true });
mkdirSync(target, { recursive: true });
// Use the upstream compatibility build in both realms: the pinned desktop
// Chromium lacks APIs such as Uint8Array.toHex used by the modern worker.
const distribution = "legacy/build";
for (const name of ["pdf.mjs", "pdf.worker.mjs"]) cpSync(join(source, distribution, name), join(target, name));
for (const name of ["cmaps", "standard_fonts", "wasm", "LICENSE"]) cpSync(join(source, name), join(target, name), { recursive: true });
for (const name of ["pdf_viewer.mjs", "pdf_viewer.css", "images"]) cpSync(join(source, "legacy/web", name), join(target, name), { recursive: true });
// Upstream generic viewer styles include names shared by the application shell.
// Scope both selectors and root variables to the mounted PDF reader.
const viewerCss = readFileSync(join(target, "pdf_viewer.css"), "utf8");
writeFileSync(join(target, "pdf_viewer.css"), `@scope ([data-pdf-reader]) {\n${viewerCss.replaceAll(":root", ":scope")}\n}\n`);
function inventory(dir, prefix = "") {
  return readdirSync(dir, { withFileTypes: true }).sort((a, b) => a.name.localeCompare(b.name)).flatMap((entry) => {
    const name = prefix + entry.name;
    return entry.isDirectory() ? inventory(join(dir, entry.name), `${name}/`) : [{ path: name,
      sha256: createHash("sha256").update(readFileSync(join(dir, entry.name))).digest("hex") }];
  });
}
writeFileSync(join(target, "manifest.json"), JSON.stringify({ package: pkg.name, version: pkg.version, distribution, license: pkg.license, files: inventory(target) }, null, 2) + "\n");
console.log(`Prepared local PDF decoder ${pkg.version}`);

// Retain licenses for the two bundled layered-image decoders and their inflater.
const licenses = join(output, "licenses");
mkdirSync(licenses, { recursive: true });
for (const name of ["ag-psd", "utif", "pako"]) {
  const packageRoot = dirname(require.resolve(`${name}/package.json`));
  cpSync(join(packageRoot, "LICENSE"), join(licenses, `${name}.txt`));
}
