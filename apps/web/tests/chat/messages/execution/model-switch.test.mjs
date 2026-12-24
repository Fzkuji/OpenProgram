// Auto's reasons, the line for a model that took over, and the list of models Auto may use.
import assert from "node:assert/strict";
import { readFileSync } from "node:fs";
import test from "node:test";
import { installLoader, STUBS } from "../../../_support/load.mjs";

installLoader({ stubs: { "@/lib/i18n": STUBS.i18n } });
const { autoReason, autoRefusal, classLabel, switchCause } = await import("../../../../lib/models/auto-model.ts");
const { modelSwitchLine } = await import("../../../../components/chat/messages/execution/model-switch-notice.tsx");
const { withModel, withModels } = await import("../../../../components/settings/providers/auto-models.tsx");

const en = (text) => text;
const zh = (_en, text) => text;
const models = [{ provider: "openai", id: "gpt-6", name: "GPT-6" }, { provider: "anthropic", id: "opus", name: "Opus" }];

test("the line names who answered and what stopped the others", () => {
  const tried = [{ model: "anthropic/opus", reason: "overloaded" }];
  assert.equal(modelSwitchLine(tried, "openai/gpt-6", models, en), "GPT-6 answered: Opus was overloaded");
  assert.equal(modelSwitchLine(tried, "openai/gpt-6", models, zh), "由 GPT-6 回答：Opus 过载");
});

test("a reply that failed on every model names each of them", () => {
  const tried = [{ model: "anthropic/opus", reason: "overloaded" }, { model: "openai/gpt-6", reason: "rate_limit" }];
  assert.equal(modelSwitchLine(tried, null, models, en), "No model answered: Opus was overloaded, GPT-6 hit a limit");
  assert.equal(modelSwitchLine(tried, null, models, zh), "没有模型回答：Opus 过载，GPT-6 触发了限制");
});

test("every reason and class has words in both languages", () => {
  for (const why of ["easy", "ordinary", "hard", "kept", "images", "long", "only", "begun", "backup"]) {
    assert.notEqual(autoReason(why, en), autoReason(why, zh));
  }
  for (const tier of ["fast", "balanced", "frontier"]) assert.notEqual(classLabel(tier, en), classLabel(tier, zh));
  assert.equal(switchCause("something else", "X", en), "X failed");
  // The values of `ErrorReason` and `FailoverCategory` that have words of their own.
  for (const reason of ["rate_limit", "overloaded", "timeout", "network", "auth", "authz", "blocked", "invalid", "context", "policy", "circuit_open"]) {
    assert.notEqual(switchCause(reason, "X", en), "X failed", reason);
    assert.notEqual(switchCause(reason, "X", en), switchCause(reason, "X", zh));
  }
});

test("each refusal of Auto has words in both languages", () => {
  const source = readFileSync(new URL("../../../../../../openprogram/models/listing/auto_model.py", import.meta.url), "utf8");
  for (const name of ["NO_MODEL", "NO_IMAGE_MODEL", "NO_ALLOWED_MODEL"]) {
    const said = [...source.split(`\n${name} = (`)[1].split(")\n")[0].matchAll(/"([^"]*)"/g)].map((part) => part[1]).join("");
    assert.ok(autoRefusal(`[error] LLMError: ${said}`, en), name);
    assert.notEqual(autoRefusal(said, en), autoRefusal(said, zh));
  }
  assert.equal(autoRefusal("model not found", en), null);
});

test("one switch keeps the other entries, also those of models that are not enabled now", () => {
  assert.deepEqual(withModel(["gone/one"], "openai/gpt-6", false), ["gone/one", "openai/gpt-6"]);
  assert.deepEqual(withModel(["gone/one", "openai/gpt-6"], "openai/gpt-6", false), ["gone/one", "openai/gpt-6"]);
  assert.deepEqual(withModel(["gone/one", "openai/gpt-6"], "openai/gpt-6", true), ["gone/one"]);
  assert.deepEqual(withModel(undefined, "a/b", true), []);
  assert.deepEqual(withModels(["gone/one", "a/b"], ["a/b", "a/c"], false), ["gone/one", "a/b", "a/c"]);
  assert.deepEqual(withModels(["gone/one", "a/b", "a/c"], ["a/b", "a/c"], true), ["gone/one"]);
});
