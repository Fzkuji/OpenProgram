export type ToolSchemaError = { tool: string; path: string };

function errorText(value: string): string | null {
  const wrappedError = /^\s*\[error\] LLMError:[^\n]*?\bAPI Error:/i.test(value);
  const rawApiError = /^\s*API Error:/i.test(value);
  if (!wrappedError && !rawApiError) return null;
  const start = value.search(/\bAPI Error:/i);
  return start < 0 ? null : value.slice(start);
}

/** Recognize a gateway schema failure in persisted error output, not quoted prose. */
export function toolSchemaError(errorDetail: string | undefined, content: string): ToolSchemaError | null {
  const raw = errorText(errorDetail || "") ?? errorText(content);
  if (!raw) return null;
  const tool = raw.match(/Invalid schema for function\s+['"]([^'"]+)['"]/i)?.[1];
  const path = raw.match(/At schema path\s+([^,.;]+),/i)?.[1];
  if (!tool || !path) return null;
  return { tool, path };
}

export function toolSchemaErrorCopy(error: ToolSchemaError, text: (en: string, zh: string) => string): string {
  const field = error.path.match(/^\/properties\/([^/]+)$/)?.[1] ?? error.path;
  return text(
    `The model rejected the definition of ${error.tool}’s ${field} parameter before it could reply.`,
    `模型未能开始回复，因为 ${error.tool} 工具的参数 ${field} 定义无效。`,
  );
}
