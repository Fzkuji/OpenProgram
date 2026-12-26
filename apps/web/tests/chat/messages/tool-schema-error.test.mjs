import assert from "node:assert/strict";
import { test } from "node:test";
import { installLoader } from "../../_support/load.mjs";

installLoader();
const { isRawToolSchemaError } = await import("../../../lib/chat/transcript/tool-schema-error.ts");
const legacy = `API Error: 502 HTTP 400: {"message": "Invalid schema for function 'Workflow': At schema path /properties/args, schema must specify a type", "type": "invalid_request_error", "param": "tools[16].parameters", "code": "invalid_function_parameters"}. This is a server-side issue, usually temporary — try again in a moment.`;
const current = `API Error: HTTP 400: Invalid schema for function 'Workflow': At schema path /properties/args, schema must specify a type`;

test("only the raw refusal of a tool definition is hidden, never prose that quotes one", () => {
  for (const raw of [current, legacy, `[error] LLMError: Claude Code: ${legacy}`]) assert.equal(isRawToolSchemaError(raw), true);
  assert.equal(isRawToolSchemaError(undefined), false);
  assert.equal(isRawToolSchemaError(`Here is what I completed.\n${legacy}`), false);
  assert.equal(isRawToolSchemaError(`I saw this quoted JSON: {"message":"Invalid schema for function 'Workflow'"}`), false);
});
