"""Pi's extension of OpenProgram's: the gateway's decision and image models for codemode.

After yetone/magpie ``internal/agent/pi_extension.go`` (``piExtensionFor``,
``piExtensionSynced``, ``piExtensionPath``, ``piInput``) and its embedded
``pi_extension.ts`` (MIT License, Copyright (c) yetone).

Pi's codemode calls classifier and image models (``models.classify``,
``models.generateImages``; Pi's docs/models.md). Pi's ``models.json``
defines chat models only, and a custom provider's classifier or image
models come from an extension alone (docs/custom-provider.md, "Register
mixed-operation models"). So OpenProgram writes one,
``extensions/openprogram.ts`` in Pi's agent folder, which Pi loads by
itself: the gateway's decision models as the provider
``openprogram-systemone``, on Pi's own System One client against the
gateway's ``/v1/systemone`` (``systemone.py``), and the models
``/v1/images/generations`` draws with as ``openprogram-images``, the one it
draws with by default first (``image_models.py``). A classifier is said to
take images where the gateway carries them to it. The file is written with
the provider in ``models.json`` and again as the models change, goes with it
on disconnect, and is gone while there is nothing to list. A file at that
path that doesn't open with :data:`MARK` is the user's own, and is never
written over or removed.
"""
from __future__ import annotations

import json
from pathlib import Path
from typing import Any

from .base import Wiring, Write

#: Opens the file OpenProgram writes.
MARK = "// openprogram: written by OpenProgram"
FILE = "openprogram.ts"

#: The extension, ``__OPENPROGRAM__`` standing for its models, the
#: gateway's address and the key (magpie ``pi_extension.ts``).
SOURCE = MARK + """, and written again as its models change.
// OpenProgram's decision models (System One) and image models, for codemode's
// models.classify() and models.generateImages(). Pi's models.json holds chat
// models only, so they are registered here, as providers openprogram-systemone
// and openprogram-images. Disconnect Pi in OpenProgram to have this file gone;
// with this first line changed, OpenProgram leaves the file to you.
const OPENPROGRAM = __OPENPROGRAM__;

export default async function (pi) {
	// a Pi older than its classifier models (1.x) has no such module, or a
	// System One provider without classify: it gets nothing from here
	let typesafe;
	try {
		const { builtinProviders } = await import("@earendil-works/pi-ai/providers/all");
		typesafe = builtinProviders().find((p) => p.id === "typesafe");
	} catch {
		return;
	}
	if (typeof typesafe?.classify !== "function") return;
	const cost = { input: 0, output: 0, cacheRead: 0, cacheWrite: 0 };
	if (OPENPROGRAM.classifiers.length)
		pi.registerProvider("openprogram-systemone", {
			name: "OpenProgram System One",
			baseUrl: OPENPROGRAM.baseUrl,
			apiKey: OPENPROGRAM.apiKey,
			// OpenProgram's /v1/systemone takes TypeSafe's System One protocol for
			// every decision model, and a request's images as "images", data: URLs,
			// not TypeSafe's assets
			models: OPENPROGRAM.classifiers.map((m) => ({
				type: "classifier", api: "typesafe-system-one", id: m.id, name: m.name, input: m.input ?? ["text"], cost, contextWindow: 64000,
				compat: { imageInput: "images", sendImageOptInHeader: false },
			})),
			classifiers: {
				"typesafe-system-one": { classify: (model, context, options) => typesafe.classify(model, context, options) },
			},
		});
	if (OPENPROGRAM.images.length)
		pi.registerProvider("openprogram-images", {
			name: "OpenProgram Images",
			baseUrl: OPENPROGRAM.baseUrl,
			apiKey: OPENPROGRAM.apiKey,
			models: OPENPROGRAM.images.map((m) => ({ type: "image", api: "openprogram-images", id: m.id, name: m.name, input: m.input, output: ["image"], cost })),
			images: { "openprogram-images": { generateImages: draw } },
		});
}

// draw asks OpenProgram's images API (POST …/v1/images/generations) for the
// input's text, with its images as references.
async function draw(model, context, options) {
	const out = { api: model.api, provider: model.provider, model: model.id, output: [], stopReason: "stop", timestamp: Date.now() };
	try {
		const prompt = context.input.filter((b) => b.type === "text").map((b) => b.text).join("\\n");
		const images = context.input.filter((b) => b.type === "image").map((b) => `data:${b.mimeType};base64,${b.data}`);
		const body = { model: model.id, prompt, response_format: "b64_json" };
		if (images.length) body.images = images;
		const res = await (options?.fetch ?? fetch)(new URL("images/generations", `${model.baseUrl.replace(/\\/+$/u, "")}/`), {
			method: "POST",
			headers: { "content-type": "application/json", authorization: `Bearer ${options?.apiKey ?? ""}`, ...options?.headers },
			body: JSON.stringify(body),
			signal: options?.signal,
		});
		const text = await res.text();
		let got;
		try {
			got = JSON.parse(text);
		} catch {
			got = undefined;
		}
		if (!res.ok) throw new Error(`OpenProgram answered ${res.status}: ${got?.error?.message ?? text.slice(0, 500)}`);
		if (got?.text) out.output.push({ type: "text", text: got.text });
		for (const d of got?.data ?? []) {
			if (d.b64_json) out.output.push({ type: "image", data: d.b64_json, mimeType: d.mime_type ?? "image/png" });
			else if (d.url) out.output.push({ type: "text", text: d.url });
		}
		const u = got?.usage;
		if (u) {
			const input = u.input_tokens ?? 0;
			const output = u.output_tokens ?? 0;
			out.usage = { input, output, cacheRead: 0, cacheWrite: 0, totalTokens: u.total_tokens ?? input + output, cost: { ...cost0, total: 0 } };
		}
	} catch (error) {
		out.stopReason = options?.signal?.aborted ? "aborted" : "error";
		out.errorMessage = error instanceof Error ? error.message : String(error);
	}
	return out;
}

const cost0 = { input: 0, output: 0, cacheRead: 0, cacheWrite: 0 };
"""


def path_in(folder: Path) -> Path:
    """OpenProgram's extension in Pi's agent folder (magpie ``piExtensionPath``)."""
    return folder / "extensions" / FILE


def pi_input(images: bool) -> list[str]:
    """A model's input as Pi takes it (magpie ``piInput``): pi-ai's input
    modalities are text and image alone."""
    return ["text", "image"] if images else ["text"]


def classifiers() -> list[dict[str, Any]]:
    """The decision models, as the extension registers them."""
    from ..systemone import decision_models
    try:
        found = decision_models()
    except Exception:  # noqa: BLE001 - a list that can't be read lists nothing
        return []
    return [{"id": m["id"], "name": m["label"], "input": pi_input(m["images"])} for m in found]


def drawers() -> list[dict[str, Any]]:
    """The image models, as the extension registers them."""
    from ..image_models import image_models
    try:
        found = image_models()
    except Exception:  # noqa: BLE001 - a list that can't be read lists nothing
        return []
    return [{"id": m["id"], "name": m["name"], "input": pi_input(m["images"])} for m in found]


def source(base_url: str, key: str) -> str:
    """The extension for a gateway at ``base_url`` (its ``/v1``) and ``key``;
    ``""`` when there is no decision or image model to list (magpie
    ``piExtensionFor``)."""
    listed, drawn = classifiers(), drawers()
    if not listed and not drawn:
        return ""
    data = json.dumps({"baseUrl": base_url, "apiKey": key, "classifiers": listed, "images": drawn},
                      ensure_ascii=False)
    return SOURCE.replace("__OPENPROGRAM__", data, 1)


def ours(path: Path) -> bool:
    """No file there, or one OpenProgram wrote."""
    try:
        return path.read_text(encoding="utf-8").lstrip("﻿").startswith(MARK)
    except FileNotFoundError:
        return True
    except (OSError, UnicodeDecodeError):
        return False  # unknown: neither written over nor removed


def writes(folder: Path, at: Wiring) -> list[Write]:
    """The extension's part of Pi's wiring (magpie ``piExtensionSynced``):
    the file whole while there is something to list, a model list rewritten
    as the catalog changes, and taken out on disconnect. With nothing to list
    a file of OpenProgram's goes; one of the user's is left as it is."""
    path = path_in(folder)
    if not ours(path):
        return []
    text = source(at.base("openai-chat"), at.key)
    recorded = str(path) in (at.previous.get("files") or {})
    if path.exists() and (not text or not recorded):
        # one of OpenProgram's with nothing to list, or left from an earlier
        # connect its record no longer names: gone, not kept as the user's
        path.unlink()
    if not text:
        return []
    return [Write(path, "file", content=text, listing=True)]
