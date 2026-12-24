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

/** The class Auto puts a model in, read from its price. */
export function classLabel(tier: string, text: Text): string {
  switch (tier) {
    case "fast": return text("Fast", "快速");
    case "frontier": return text("Frontier", "前沿");
    default: return text("Balanced", "均衡");
  }
}

/** Why Auto chose a model, as a short phrase beside the model's name. */
export function autoReason(why: string, text: Text): string {
  switch (why) {
    case "easy": return text("for a simple message", "消息简单");
    case "hard": return text("for a demanding message", "消息较复杂");
    case "kept": return text("same as before, its cache is warm", "沿用上一个模型，缓存仍有效");
    case "images": return text("the one that reads images", "能读图片的模型");
    case "long": return text("the one this conversation fits", "能容纳这个对话的模型");
    case "only": return text("the only one it may use", "唯一可用的模型");
    case "begun": return text("the one this turn began with", "这一轮开始时的模型");
    case "backup": return text("in place of the one chosen first", "代替先选的模型");
    default: return text("for an ordinary message", "普通消息");
  }
}

/** Why Auto chose no model at all, from the failure it ends the reply with
 *  (`NO_MODEL` and its neighbours in auto_model.py); null for any other. */
export function autoRefusal(said: string, text: Text): string | null {
  if (said.includes("Auto found no model that can answer")) {
    return text(
      "Auto found no model that can answer — enable a model of a connected provider in Settings → Model Services, or pick a model.",
      "“自动”没有找到能回答的模型 —— 在 设置 → 模型服务 启用一个已连接服务商的模型，或直接选择模型。",
    );
  }
  if (said.includes("Auto found no enabled model that reads images")) {
    return text(
      "None of the models Auto may use reads images — allow or enable one in Settings → Model Services, or send the message without the image.",
      "“自动”可以使用的模型都不能读图片 —— 在 设置 → 模型服务 允许或启用一个，或去掉图片再发送。",
    );
  }
  if (said.includes("None of the models Auto may use can answer now")) {
    return text(
      "None of the models Auto may use can answer now — allow more in Settings → Model Services → Behavior, or pick a model.",
      "“自动”可以使用的模型现在都不能回答 —— 在 设置 → 模型服务 → 行为 里允许更多模型，或直接选择模型。",
    );
  }
  return null;
}

/** What stopped a model before another one answered. */
export function switchCause(reason: string, name: string, text: Text): string {
  switch (reason) {
    case "rate_limit": return text(`${name} hit a limit`, `${name} 触发了限制`);
    case "overloaded": return text(`${name} was overloaded`, `${name} 过载`);
    case "timeout": return text(`${name} did not answer in time`, `${name} 超时未回答`);
    case "network": return text(`${name} could not be reached`, `连不上 ${name}`);
    case "auth": return text(`${name} refused the sign-in`, `${name} 拒绝了登录凭证`);
    case "authz": return text(`${name} is not part of the plan`, `套餐里没有 ${name}`);
    case "circuit_open": return text(`${name} failed several times just before`, `${name} 刚才连续失败`);
    case "blocked": return text(`${name} refused this network address`, `${name} 拒绝了当前网络地址`);
    case "invalid": return text(`${name} did not accept the request`, `${name} 不接受这个请求`);
    case "context": return text(`the conversation is too long for ${name}`, `对话超出了 ${name} 的上下文长度`);
    case "policy": return text(`${name} refused the message`, `${name} 拒绝了这条消息`);
    default: return text(`${name} failed`, `${name} 出错了`);
  }
}

/** One line on the models that failed: who answered in their place, or that none did. */
export function switchLine(
  tried: readonly { model: string; reason: string }[], answered: string | null, name: (ref: string) => string, text: Text,
): string {
  const causes = tried.map((item) => switchCause(item.reason, name(item.model), text)).join(text(", ", "，"));
  return answered
    ? text(`${name(answered)} answered: ${causes}`, `由 ${name(answered)} 回答：${causes}`)
    : text(`No model answered: ${causes}`, `没有模型回答：${causes}`);
}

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
