/** Whether a selection can be an entry: one line, no longer than a value people pick out by hand,
 *  and not a secret the chat shows as dots (secret-mask.ts). */
export const canHide = (selected: string) => selected.length >= 6 && selected.length <= 200 && !/[\r\n•]/.test(selected);
