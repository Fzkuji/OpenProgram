import assert from "node:assert/strict";
import { describe, test } from "node:test";
import { installLoader } from "../../_support/load.mjs";

installLoader();
const { toolSchemaError, toolSchemaErrorCopy } = await import("../../../lib/chat/transcript/tool-schema-error.ts");
const legacy = `API Error: 502 HTTP 400: {"message": "Invalid schema for function 'Workflow': At schema path /properties/args, schema must specify a type", "type": "invalid_request_error", "param": "tools[16].parameters", "code": "invalid_function_parameters"}. This is a server-side issue, usually temporary — try again in a moment.`;
const current = `API Error: HTTP 400: Invalid schema for function 'Workflow': At schema path /properties/args, schema must specify a type`;

describe("historical tool schema failures", () => {
  test("recognizes both the legacy structured error and the current upstream detail", () => {
    const expected = { tool: "Workflow", path: "/properties/args" };
    assert.deepEqual(toolSchemaError(`[error] LLMError: Claude Code: ${legacy}`, legacy), expected);
    assert.deepEqual(toolSchemaError(current, current), expected);
  });

  test("suppresses only a raw error bubble, preserving partial assistant prose", () => {
    const parsed = toolSchemaError(legacy, `Here is what I completed before the request failed.\n${legacy}`);
    assert.ok(parsed);
    assert.deepEqual(toolSchemaError(undefined, legacy), parsed);
    assert.equal(toolSchemaError(undefined, `Here is what I completed.\n${legacy}`), null);
    assert.equal(toolSchemaError(undefined, `I saw this quoted JSON: {"message":"Invalid schema for function 'Workflow'"}`), null);
  });

  test("copy identifies the tool and parameter without markdown or an unsupported action", () => {
    const error = toolSchemaError(current, current);
    assert.ok(error);
    const copy = toolSchemaErrorCopy(error, (en) => en);
    assert.equal(copy, "The model rejected the definition of Workflow’s args parameter before it could reply.");
    assert.doesNotMatch(copy, /`|try again|check the tool configuration/i);
    assert.equal(toolSchemaErrorCopy(error, (_en, zh) => zh), "模型未能开始回复，因为 Workflow 工具的参数 args 定义无效。");
  });
});
