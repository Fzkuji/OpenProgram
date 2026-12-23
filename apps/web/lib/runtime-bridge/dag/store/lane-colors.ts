/** The lane colour of each node of the graph last drawn, so a list of
 *  branches can match its rows to the graph's lanes. */
let colors: Record<string, string> = {};

export function laneColors(): Record<string, string> {
  return colors;
}

export function setLaneColors(next: Record<string, string>): void {
  colors = next;
}
