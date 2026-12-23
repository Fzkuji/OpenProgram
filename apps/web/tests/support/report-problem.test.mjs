// The GitHub form's address: the fields of bug.yml, and short enough for GitHub.
import assert from "node:assert/strict";
import { readFileSync } from "node:fs";
import test from "node:test";

import { installLoader } from "../_support/load.mjs";

installLoader({});
const { issueAddress } = await import("../../lib/support/report-problem.ts");
const facts = { issue_url: "https://github.com/o/r/issues/new", version: "1.2.3", environment: "Windows, Python 3.12", file_name: "f.zip" };

test("the fields it fills in are the form's", () => {
  const form = readFileSync(new URL("../../../../.github/ISSUE_TEMPLATE/bug.yml", import.meta.url), "utf8");
  const fields = new URL(issueAddress(facts, " It & stops? ", "browser")).searchParams;
  assert.equal(fields.get("template"), "bug.yml");
  assert.equal(fields.get("problem"), "It & stops?");
  assert.equal(fields.get("version"), "1.2.3");
  assert.equal(fields.get("environment"), "Windows, Python 3.12, browser");
  for (const id of ["problem", "version", "environment"]) assert.match(form, new RegExp(`id: ${id}\\b`));
  assert.equal(new URL(issueAddress(facts, "", "browser")).searchParams.has("problem"), false);
});

test("a long description is cut between characters", () => {
  const address = issueAddress(facts, "😀文".repeat(5000), "browser");
  assert.ok(address.length <= 7500);
  const problem = new URL(address).searchParams.get("problem");
  assert.ok(problem.length > 500 && problem.endsWith("…") && !problem.includes("\ufffd"));
});
