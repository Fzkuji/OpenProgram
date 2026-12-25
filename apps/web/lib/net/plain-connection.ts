import { isLoopbackHost } from "./loopback-host.ts";

/** Whether others on the network can read what this page sends to the computer that serves it: it was opened over
 *  http, such as with Same Wi-Fi, and neither on that computer nor over the tailnet, which encrypts the way. */
export function isPlainConnection(at: Pick<Location, "protocol" | "hostname"> | undefined = globalThis.location): boolean {
  if (at?.protocol !== "http:" || isLoopbackHost(at.hostname)) return false;
  const [first, second] = at.hostname.split(".").map(Number);
  return !(first === 100 && second >= 64 && second < 128);
}
