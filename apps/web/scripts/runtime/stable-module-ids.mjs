/**
 * Number the browser bundle's modules by where they are in the repository.
 *
 * Webpack hashes a module's identifier for its number, after making paths in
 * it relative. A page's entry module escapes that: Next puts its files in a
 * loader's query as percent-encoded JSON, so the number came from the
 * checkout's folder, and every page's chunk differed between two checkouts of
 * one commit. A number that is taken goes to the next free one, so now and
 * then another module moved with them.
 *
 * Two more things keep a number in place while code around it changes. A
 * module that webpack merged others into is named by itself, not by what was
 * merged. And numbers are handed out in the order of names, from a range wide
 * enough that two modules rarely want the same one.
 */
import { createHash } from "node:crypto";

const NAME = "StableModuleIds";
export const RANGE = 10_000_000;

const slashes = (text) => text.replace(/\\+/g, "/");

/** A module's identifier without the repository's folder, with `/` on every platform. */
export function stableName(identifier, root) {
  let text = identifier;
  try {
    text = decodeURIComponent(identifier);
  } catch {
    // A "%" that is not an escape: nothing in it is encoded.
  }
  return slashes(text).replaceAll(slashes(root).replace(/\/$/, ""), "");
}

/** A number for each distinct entry of `names`, the same for the same names in any order. */
export function assignIds(names, range = RANGE) {
  const ids = new Map();
  const taken = new Set();
  for (const name of [...new Set(names)].sort()) {
    for (let attempt = 0; ; attempt += 1) {
      const id = createHash("sha256").update(`${attempt}\0${name}`).digest().readUIntBE(0, 6) % range;
      if (taken.has(id)) continue;
      taken.add(id);
      ids.set(name, id);
      break;
    }
  }
  return ids;
}

export class StableModuleIds {
  constructor(root) {
    this.root = root;
  }

  apply(compiler) {
    compiler.hooks.compilation.tap(NAME, (compilation) => {
      // Before webpack's own numbering, which then finds every module numbered.
      compilation.hooks.moduleIds.tap({ name: NAME, stage: -100 }, (modules) => {
        const graph = compilation.chunkGraph;
        const named = new Map();
        for (const module of modules) {
          if (!module.needId || graph.getModuleId(module) !== null || graph.getNumberOfModuleChunks(module) === 0) continue;
          let name = stableName((module.rootModule ?? module).identifier(), this.root);
          if (named.has(name)) name = stableName(module.identifier(), this.root);
          if (named.has(name)) throw new Error(`two modules have one name: ${name}`);
          named.set(name, module);
        }
        for (const [name, id] of assignIds(named.keys())) graph.setModuleId(named.get(name), id);
      });
    });
  }
}
