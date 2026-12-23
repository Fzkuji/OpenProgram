// Settings > Backup: waiting for a restore over the restart, and what a failed one says.
import assert from "node:assert/strict";
import { readFileSync } from "node:fs";
import test from "node:test";

import { installLoader } from "../_support/load.mjs";

installLoader({
  replace: { "/lib/settings/settings-urls.ts": 'export const BACKUPS_URL = "/api/backups";' },
});
const { backupDownloadUrl, restoreOutcome, waitForRestore } = await import("../../lib/settings/backups.ts");
const en = (english) => english;

test("the wait goes on while the Worker is away, until this restore's outcome", async () => {
  const answers = [
    () => { throw new Error("connection refused"); },
    () => ({ ok: false, status: 503 }),
    () => ({ ok: true, json: async () => ({ last_restore: { id: "old", ok: true } }) }),
    () => ({ ok: true, json: async () => ({ last_restore: { id: "mine", ok: true } }) }),
  ];
  globalThis.fetch = async () => answers.shift()();
  assert.deepEqual(await waitForRestore("mine", { lookMs: 1 }), { id: "mine", ok: true });
  assert.equal(answers.length, 0);
  globalThis.fetch = async () => ({ ok: false });
  assert.equal(await waitForRestore("mine", { lookMs: 1, waitMs: 5 }), null);
});

test("a failure says whether the earlier state is back", () => {
  assert.match(restoreOutcome({ id: "a", ok: false, error: "bad file", previous_state: true }, en), /Nothing was changed\. bad file/);
  assert.match(restoreOutcome({ id: "a", ok: false, safety: "s.tar.gz", previous_state: false }, en), /in the backup s\.tar\.gz/);
  assert.match(restoreOutcome(null, en), /no result in time/);
  assert.equal(backupDownloadUrl("a b.tar.gz"), "/api/backups/a%20b.tar.gz/download");
});

test("the page is in the Settings navigation", () => {
  const read = (path) => readFileSync(new URL(`../../${path}`, import.meta.url), "utf8");
  assert.match(read("components/settings/settings-tabs-layout.tsx"), /href: "\/settings\/backup"/);
  assert.match(read("app/(shell)/settings/backup/page.tsx"), /BackupSettings/);
});
