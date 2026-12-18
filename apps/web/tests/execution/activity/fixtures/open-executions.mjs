/** Executions as the Worker lists them to Activity: the ones still open,
 *  each saying which sub-agents it is under and which scheduled task started
 *  its run. The ones that ended come with a run's events instead. */
const ENDED = new Set(["completed", "failed", "cancelled", "interrupted", "reconciliation_required"]);

export function openExecutions(all) {
  const byId = new Map(all.map(item => [item.execution_id, item]));
  const above = item => {
    const line = [];
    for (let at = item; at; at = byId.get(at.parent_execution_id)) line.push(at);
    return line;
  };
  const listed = all.map(item => {
    const line = above(item);
    return { ...item, sub_agents: line.filter(at => at.display?.kind === "job_agent").map(at => at.execution_id), scheduled_task_id: line.at(-1).scheduled_task_id ?? null };
  });
  const open = listed.filter(item => !ENDED.has(item.status));
  return {
    executions: open,
    execution: id => open.find(item => item.execution_id === id) ?? null,
    total: all.length,
    ended: Object.fromEntries(listed.filter(item => ENDED.has(item.status)).map(item => [item.execution_id, item])),
  };
}
