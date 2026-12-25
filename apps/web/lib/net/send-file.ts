/**
 * A file as the body of a POST, with the progress of its bytes. `fetch` tells
 * nothing about a body on its way, so this is an XMLHttpRequest; refusals are
 * the {@link HttpError}s of `jsonFetch`, and a broken connection is a TypeError
 * as there.
 */
import { HttpError } from "./fetch-client.ts";
import { waitForOwnerAuthBootstrap } from "./auth/owner-auth-bootstrap.ts";
import { recoverOwnerAuth } from "./auth/owner-auth-recovery.ts";

export async function sendFile(url: string, file: Blob, signal: AbortSignal, onProgress: (bytes: number) => void): Promise<void> {
  await waitForOwnerAuthBootstrap();
  let answer = await post(url, file, signal, onProgress);
  if (answer.status === 401 && await recoverOwnerAuth()) answer = await post(url, file, signal, onProgress);
  if (answer.status >= 200 && answer.status < 300) return;
  let said: { error?: string; code?: string } = {};
  try { said = JSON.parse(answer.body) as typeof said; } catch { /* not JSON: the status says it */ }
  throw new HttpError(said.error || `HTTP ${answer.status}`, answer.status, said.code, answer.body);
}

function post(url: string, file: Blob, signal: AbortSignal, onProgress: (bytes: number) => void): Promise<{ status: number; body: string }> {
  return new Promise((resolve, reject) => {
    if (signal.aborted) { reject(new DOMException("aborted", "AbortError")); return; }
    const request = new XMLHttpRequest();
    const abort = () => request.abort();
    request.open("POST", url);
    request.setRequestHeader("Content-Type", "application/octet-stream");
    request.upload.onprogress = (event) => onProgress(event.loaded);
    request.onload = () => resolve({ status: request.status, body: request.responseText });
    request.onerror = () => reject(new TypeError("Failed to fetch"));
    request.onabort = () => reject(new DOMException("aborted", "AbortError"));
    request.onloadend = () => signal.removeEventListener("abort", abort);
    signal.addEventListener("abort", abort);
    request.send(file);
  });
}
