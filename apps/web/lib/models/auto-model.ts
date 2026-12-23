/**
 * Auto: the choice that lets OpenProgram pick a model for each message. A
 * conversation or an Agent on Auto stores the pair `auto` / `auto` where
 * another stores a provider and a model (openprogram/models/auto_ref.py);
 * the reply names the model that answered (`ChatMsg.modelRef`).
 */
export const AUTO = { provider: "auto", model: "auto" } as const;

/** Its thinking levels: those most models have (thinking_effort.py); the
 *  chosen model takes the nearest of its own. */
export const AUTO_LEVELS = ["low", "medium", "high"] as const;
export const AUTO_DEFAULT_LEVEL = "medium";

type Text = (en: string, zh: string) => string;

export const isAuto = (provider?: string | null): boolean => provider === AUTO.provider;

export const autoLabel = (text: Text): string => text("Auto", "自动");

export const autoDetail = (text: Text): string => text(
  "Picks one of your enabled models for each message. The reply names the model that answered.",
  "为每条消息从已启用的模型里选一个，回复下方会标出由哪个模型回答。",
);

/** A search in the model menu that Auto answers to, in either language. */
export const matchesAuto = (query: string): boolean => {
  const wanted = query.trim().toLowerCase();
  return "auto".includes(wanted) || "自动".includes(wanted);
};

/** The model a reply names: its display name, else its id without the
 *  provider. Null for a row that names none, or one an outside agent wrote. */
export function answeredBy(
  ref: string | undefined,
  models: readonly { provider: string; id: string; name: string }[] | undefined,
): { provider: string; name: string } | null {
  const cut = ref ? ref.indexOf("/") : -1;
  if (!ref || cut < 1) return null;
  // An outside agent on an OpenProgram model (`codex-harness/openprogram:openai/gpt`)
  // names that model.
  const rest = ref.slice(cut + 1);
  if (rest.startsWith("openprogram:")) return answeredBy(rest.slice("openprogram:".length), models);
  const provider = ref.slice(0, cut);
  const id = rest;
  if (!id || isAuto(provider)) return null;
  return { provider, name: models?.find((m) => m.provider === provider && m.id === id)?.name || id };
}
