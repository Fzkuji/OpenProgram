/** Conversations read because the pointer rests on them, not opened yet. Their
 *  read fills their own view and nothing the open conversation shows. */
const ahead = new Set<string>();

export const noteReadAhead = (id: string): void => { ahead.add(id); };
export const isReadAhead = (id: string): boolean => ahead.has(id);
/** The conversation is being opened: its reads count as any other's. */
export const endReadAhead = (id: string): void => { ahead.delete(id); };
