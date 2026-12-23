export type Utf16Encoding = "utf-16le" | "utf-16be";

/** The UTF-16 encoding a byte order mark at the start of a file states.
 *  Windows PowerShell 5.1 writes redirected output this way, regedit its exports. */
export function utf16Encoding(bytes: Uint8Array): Utf16Encoding | null {
  if (bytes[0] === 0xff && bytes[1] === 0xfe) return "utf-16le";
  if (bytes[0] === 0xfe && bytes[1] === 0xff) return "utf-16be";
  return null;
}

/** How the bytes of a document read: strictly as UTF-8, or as the UTF-16 their
 *  mark states. Bytes that do not decode, or decode to a NUL, are binary: a
 *  binary file can begin with the same two bytes as a mark. */
export async function classifyDocument(document: Blob): Promise<{ binary: boolean; encoding?: Utf16Encoding }> {
  const bytes = new Uint8Array(await document.arrayBuffer());
  const encoding = utf16Encoding(bytes) ?? undefined;
  try {
    const text = new TextDecoder(encoding ?? "utf-8", { fatal: true }).decode(bytes);
    return text.includes("\0") ? { binary: true } : { binary: false, encoding };
  } catch { return { binary: true }; }
}

/** The text of a document's bytes. `Blob.text()` always decodes UTF-8. */
export async function documentText(document: Blob): Promise<string> {
  const encoding = utf16Encoding(new Uint8Array(await document.slice(0, 2).arrayBuffer()));
  return encoding ? new TextDecoder(encoding).decode(await document.arrayBuffer()) : document.text();
}
