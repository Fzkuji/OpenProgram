"use client";

import { useLayoutEffect, useState } from "react";

type Functions = Record<string, (...args: unknown[]) => unknown>;

/** Functions under names that never change, each running the version it was
 *  last given. */
class LatestFunctions<T extends object> {
  readonly stable: T;
  private latest: T;

  constructor(functions: T) {
    this.latest = functions;
    this.stable = Object.fromEntries(Object.keys(functions).map(
      (name) => [name, (...args: unknown[]) => (this.latest as Functions)[name](...args)])) as T;
  }

  update(functions: T): void {
    this.latest = functions;
  }
}

/** `functions` as one object whose functions never change and always run the
 *  latest render's version: for handlers handed to memoized parts, which
 *  then neither render again for them nor run old ones. */
export function useLatestFunctions<T extends object>(functions: T): T {
  const [latest] = useState(() => new LatestFunctions(functions));
  useLayoutEffect(() => latest.update(functions));
  return latest.stable;
}
