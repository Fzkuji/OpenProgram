// A Settings page's links load no other page beside it; every one is in the list the window reads ahead once its first screen stands.
import assert from "node:assert/strict";
import { readFileSync } from "node:fs";
import test from "node:test";

const read = (path) => readFileSync(new URL(`../../${path}`, import.meta.url), "utf8");

test("every page of the Settings rail is read ahead, and none by its link", () => {
  const listed = [...read("components/settings/settings-tabs.ts").matchAll(/\{ id: "([a-z]+)"/g)].map(([, id]) => `/settings/${id}`);
  assert.equal(listed.length, 20);
  const ahead = read("components/app-core.tsx").match(/const WARM_ROUTES = \[([^\]]*)\]/)[1];
  assert.deepEqual(listed.filter((href) => !ahead.includes(`"${href}"`)), []);
  assert.match(read("components/ui/secondary-rail.tsx"), /<Link\s+href=\{href\}[^>]*?prefetch=\{false\}/s);
});
