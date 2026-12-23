/** The row to show once the branch now being read is on screen, set by
 *  whoever asks for that branch and cleared by the list that shows it. */
export const rowToShow: {
  /** The message scrolled to after a checkout. */
  message: string | null;
  /** Back on the parent branch, the sub-agent's row: the head of the
   *  sub-agent's branch and the reply that started it. */
  subAgent: { head: string; anchor: string } | null;
} = { message: null, subAgent: null };
