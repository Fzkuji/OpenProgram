/** Whether a text of a failed reply is the raw refusal of a tool definition, not prose that quotes one.
 *  The Worker words that failure (`openprogram/state/messages/failure_text.py`). */
export function isRawToolSchemaError(value: string | undefined): boolean {
  return /^\s*(?:\[error\] LLMError:[^\n]*?\b)?API Error:/i.test(value ?? "")
    && /Invalid schema for function\s+['"][^'"]+['"]/i.test(value ?? "")
    && /At schema path\s+[^,.;]+,/i.test(value ?? "");
}
