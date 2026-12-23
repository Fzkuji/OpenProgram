import assert from "node:assert/strict";
import test, { after } from "node:test";
import { mkdtemp, rm } from "node:fs/promises";
import { dirname, join } from "node:path";
import { fileURLToPath, pathToFileURL } from "node:url";
import { build } from "esbuild";

// The Worker keeps processes ready for the applications a window shows; the
// window names all of them on each change and each time its socket opens.
const root = dirname(fileURLToPath(new URL("../../package.json", import.meta.url)));
const dir = await mkdtemp(join(root, ".shown-applications-"));
after(() => rm(dir, { recursive: true, force: true }));
await build({
  absWorkingDir: root,
  stdin: { contents: "export { showApplication } from './lib/applications/shown-applications'; export { dispatchOpened } from './lib/net/ws/change-bus'; export { setSocket } from './lib/runtime-bridge/state';", resolveDir: root },
  bundle: true, format: "esm", platform: "node", packages: "external",
  tsconfig: join(root, "tsconfig.json"), outfile: join(dir, "probe.mjs"),
});
globalThis.WebSocket ??= class {};
const { showApplication, dispatchOpened, setSocket } = await import(pathToFileURL(join(dir, "probe.mjs")));
const settled = () => new Promise(resolve => setTimeout(resolve, 0));

test("a window names every application it shows, on a change and on a connection", async () => {
  const sent = [];
  const told = () => sent.splice(0).map(frame => (assert.equal(frame.action, "application_windows"), frame.applications));
  setSocket({ readyState: WebSocket.OPEN, send: text => sent.push(JSON.parse(text)) });
  dispatchOpened();
  await settled();
  assert.deepEqual(told(), [], "a window without an application says nothing");

  const first = showApplication("a");
  const preview = showApplication("a");
  const other = showApplication("b");
  await settled();
  assert.deepEqual(told(), [["a", "b"]]);

  first();
  await settled();
  assert.deepEqual(told(), [], "another view of the application is left");
  dispatchOpened();
  await settled();
  assert.deepEqual(told(), [["a", "b"]]);

  preview();
  await settled();
  other();
  await settled();
  assert.deepEqual(told(), [["b"], []]);
});
