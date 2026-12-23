// Auto's words and the name a reply gives the model that wrote it.
import assert from "node:assert/strict";
import { test } from "node:test";
import { installLoader } from "../../_support/load.mjs";

installLoader({});
const { answeredBy, autoLabel, isAuto, matchesAuto } = await import("../../../lib/models/auto-model.ts");

const models = [{ provider: "openai", id: "gpt-6", name: "GPT-6" }, { provider: "openrouter", id: "acme/one", name: "One" }];

test("a reply names its model by display name, else by id", () => {
  assert.deepEqual(answeredBy("openai/gpt-6", models), { provider: "openai", name: "GPT-6" });
  assert.deepEqual(answeredBy("openrouter/acme/one", models), { provider: "openrouter", name: "One" });
  assert.deepEqual(answeredBy("openai/gpt-gone", models), { provider: "openai", name: "gpt-gone" });
  assert.deepEqual(answeredBy("openai/gpt-6", undefined), { provider: "openai", name: "gpt-6" });
});

test("an outside agent on an OpenProgram model names that model", () => {
  assert.deepEqual(answeredBy("codex-harness/openprogram:openai/gpt-6", models), { provider: "openai", name: "GPT-6" });
});

test("a row that names no model shows none", () => {
  for (const ref of [undefined, "", "gpt-6", "openai/", "auto/auto"]) assert.equal(answeredBy(ref, models), null);
});

test("Auto is found in either language", () => {
  assert.equal(isAuto("auto"), true);
  assert.equal(isAuto("openai"), false);
  assert.equal(matchesAuto("Aut"), true);
  assert.equal(matchesAuto("自动"), true);
  assert.equal(matchesAuto("gpt"), false);
  assert.equal(autoLabel((en, zh) => zh), "自动");
});
