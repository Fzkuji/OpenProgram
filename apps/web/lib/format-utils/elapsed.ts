import { whenChanges } from "../clock/use-now.ts";
import { formatElapsed } from "./elapsed-text.ts";

export { formatElapsed };

/** When `formatElapsed` of a running time next reads differently. */
export const ELAPSED_CADENCE = whenChanges(elapsed => formatElapsed(elapsed / 1000));
