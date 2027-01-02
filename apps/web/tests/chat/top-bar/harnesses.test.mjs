// A conversation's harness (Codex) as the composer's chips read it: which
// provider a harness's models pin, the OpenProgram models run through it,
// why a harness cannot be picked, and the agent rows its Agent chip lists.
import assert from "node:assert/strict";
import { test } from "node:test";
import { installLoader } from "../../_support/load.mjs";

installLoader();
const H = await import("../../../lib/models/harnesses.ts");

const codex = (fields = {}) => ({
  id: "codex", provider: "codex-harness", label: "Codex", installed: true, version: "0.153.4", signedIn: true,
  models: [
    { id: "gpt-5.6-sol", label: "GPT-5.6 Sol", default: false, efforts: ["low", "high"] },
    { id: "gpt-6-astra", label: "GPT-6 Astra", default: true, efforts: ["low"], personality: true },
  ],
  agents: [
    { id: "default", label: "Default", kind: "default", default: true },
    { id: "profile:fast", label: "fast", kind: "profile" },
    { id: "personality:friendly", label: "Friendly", kind: "personality" },
  ],
  ...fields,
});

test("a harness's models pin its own provider, which shows its maker's logo", () => {
  assert.equal(H.harnessProvider("codex"), "codex-harness");
  assert.equal(H.harnessOf("codex-harness"), "codex");
  assert.equal(H.harnessOf("openai"), null);
  assert.ok(H.isHarnessProvider("codex-harness"));
  assert.ok(!H.isHarnessProvider("openai-codex"));
  assert.equal(H.harnessMark("codex-harness"), "openai");
  assert.equal(H.harnessMark("deepseek"), "deepseek");
});

test("an OpenProgram model run in a harness is openprogram:<provider>/<model>", () => {
  assert.equal(H.gatewayRef("openrouter", "a/b"), "openprogram:openrouter/a/b");
  assert.deepEqual(H.gatewayModel("openprogram:openrouter/a/b"), { provider: "openrouter", model: "a/b" });
  assert.equal(H.gatewayModel("gpt-6-astra"), null);
  assert.equal(H.gatewayModel("openprogram:openrouter/"), null);
});

test("a harness switch takes its default model; one not installed or signed out says why", () => {
  assert.equal(H.defaultModel(codex()).id, "gpt-6-astra");
  assert.equal(H.unavailable(codex()), null);
  assert.equal(H.unavailable(codex({ installed: false })), "not_installed");
  assert.equal(H.unavailable(codex({ signedIn: false })), "not_signed_in");
});

test("the chat's Harness menu leaves out an agent that is not installed, unless this conversation uses it", () => {
  assert.equal(H.listedInChat(codex(), null), true);
  assert.equal(H.listedInChat(codex({ installed: false }), null), false);
  assert.equal(H.listedInChat(codex({ installed: false }), "codex"), true);
  assert.equal(H.listedInChat(codex({ signedIn: false }), null), true);
});

test("personalities are offered only for a model that takes one", () => {
  const ids = (model) => H.agentChoices(codex(), model).map((agent) => agent.id);
  assert.deepEqual(ids("gpt-6-astra"), ["default", "profile:fast", "personality:friendly"]);
  assert.deepEqual(ids("gpt-5.6-sol"), ["default", "profile:fast"]);
  assert.deepEqual(ids("openprogram:deepseek/deepseek-v4"), ["default", "profile:fast"]);
});

test("an ACP agent pins its own provider; one the person added is told by its form", () => {
  assert.equal(H.harnessProvider("grok"), "grok-harness");
  assert.equal(H.harnessOf("copilot-harness"), "copilot");
  assert.equal(H.agentLogo("grok"), "xai");
  assert.equal(H.agentName("opencode-harness"), "OpenCode");
  assert.equal(H.harnessProvider("acp-my-agent"), "acp-my-agent-harness");
  assert.equal(H.harnessOf("acp-my-agent-harness"), "acp-my-agent");
  assert.ok(H.isHarnessProvider("acp-my-agent-harness"));
  assert.equal(H.agentName("acp-my-agent"), "my-agent");
  assert.equal(H.harnessProvider("opencode-go"), undefined);
});

test("an ACP agent that is signed out can be picked, and the chat says what it needs", () => {
  const signIn = { state: "unauthenticated", command: "opencode auth login", then: "" };
  const opencode = codex({ id: "opencode", signedIn: false, signIn });
  assert.equal(H.unavailable(opencode), null);
  assert.equal(H.harnessNeeds(opencode), "sign_in");
  assert.equal(H.harnessNeeds({ ...opencode, signedIn: true }), null);
  assert.equal(H.harnessNeeds({ ...opencode, missingEnv: ["KEY"] }), "variables");
  // Codex cannot be picked signed out, so a chat never shows the notice for it.
  assert.equal(H.harnessNeeds(codex({ signedIn: false })), null);
  assert.equal(H.harnessNeeds(undefined), null);
});

test("Antigravity effort-suffixed models and Orchestrator variants resolve label, parent and brand mark", () => {
  const antigravity = {
    id: "antigravity", provider: "antigravity-harness", label: "Antigravity", installed: true, version: "2.43.1", signedIn: true,
    models: [
      { id: "gemini-4-neon", label: "Gemini Neon", default: true, efforts: ["low", "medium", "high", "xhigh"], default_effort: "high", provider: "google" },
      { id: "gemini-helium", label: "Gemini Helium", default: false, efforts: ["low", "medium", "high"], default_effort: "high", provider: "google" },
      {
        id: "gemini-pro-orchestrator", label: "Orchestrator", default: false, efforts: [], provider: "antigravity-color",
        variants: [
          { id: "gemini-pro-orchestrator", label: "Default", default: true },
          { id: "gemini-pro-orchestrator-neon", label: "Gemini Neon", provider: "google" },
        ],
      },
      { id: "claude-opus-5-5", label: "Claude Opus 5.5", default: false, efforts: ["low", "medium", "high"], default_effort: "medium", provider: "anthropic" },
    ],
    agents: [],
  };
  assert.deepEqual(H.splitEffortModelId("gemini-4-neon-xhigh"), { base: "gemini-4-neon", effort: "xhigh" });
  assert.equal(H.antigravityEffortLabel("xhigh"), "Extra High");
  assert.equal(H.antigravityEffortLabel("high"), "High");
  assert.equal(H.activeHarnessEffort(antigravity.models[0], "gemini-4-neon", "", true), "high");
  assert.equal(H.activeHarnessEffort(antigravity.models[0], "gemini-4-neon", "xhigh", true), "xhigh");
  assert.equal(H.listedModel(antigravity, "gemini-4-neon-xhigh")?.id, "gemini-4-neon");
  assert.equal(H.listedModel(antigravity, "gemini-pro-orchestrator-neon")?.id, "gemini-pro-orchestrator");
  assert.equal(H.listedModelLabel(antigravity, "gemini-pro-orchestrator"), "Orchestrator");
  assert.equal(H.listedModelLabel(antigravity, "gemini-pro-orchestrator-neon"), "Orchestrator · Gemini Neon");
  assert.equal(H.listedModelProvider(antigravity, "claude-opus-5-5", "antigravity-harness"), "anthropic");
  assert.equal(H.listedModelProvider(antigravity, "gemini-pro-orchestrator", "antigravity-harness"), "antigravity-color");
  assert.equal(H.listedModelProvider(antigravity, "gemini-pro-orchestrator-neon", "antigravity-harness"), "google");
  assert.deepEqual(H.splitEffortModelId("gemini-4-hydrogen-tiered-high"), { base: "gemini-4-hydrogen", effort: "high" });
  assert.deepEqual(H.splitEffortModelId("Gemini Neon (XHigh)"), { base: "Gemini Neon", effort: "xhigh" });
  assert.equal(H.listedModel(antigravity, "Gemini Neon (XHigh)")?.id, "gemini-4-neon");
  // Database model id alias (`gemini-4-helium` -> `gemini-helium`) resolves label and effort cleanly.
  assert.equal(H.listedModel(antigravity, "gemini-4-helium")?.id, "gemini-helium");
  assert.equal(H.listedModelLabel(antigravity, "gemini-4-helium"), "Gemini Helium");
  assert.equal(H.listedModel(antigravity, "gemini-4-helium-high")?.id, "gemini-helium");
  assert.equal(H.activeHarnessEffort(antigravity.models[1], "gemini-4-helium", "high", true), "high");

  const claudeCode = {
    id: "claude-code", provider: "claude-code-harness", label: "Claude Code", installed: true, version: "2.1.358", signedIn: true,
    models: [
      { id: "default", label: "Default", default: true, efforts: ["low", "medium", "high"], resolved_model: "claude-opus-5-6" },
      { id: "opus", label: "Opus", default: false, efforts: ["low", "medium", "high"], resolved_model: "claude-opus-5-6" },
    ],
    agents: [],
  };
  assert.equal(H.listedModel(claudeCode, "claude-opus-5-6")?.id, "opus");
});
