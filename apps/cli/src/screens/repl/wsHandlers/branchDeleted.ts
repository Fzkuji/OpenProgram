/** What a `branch_deleted` reply tells the person, and whether the
 *  transcript must be reloaded because the selected branch was deleted
 *  and the conversation moved to another one (`new_head`). */
import { tr } from '../../../i18n.js';

export interface BranchDeletedData {
  session_id?: string;
  ok?: boolean;
  deleted?: number;
  new_head?: string | null;
  error?: string | null;
}

export function branchDeletedOutcome(d: BranchDeletedData): { text: string; reload: boolean } {
  if (!d.ok) return { text: tr(`Branch not deleted: ${d.error || tr('unknown error', '未知错误')}`, `未删除分支：${d.error || tr('unknown error', '未知错误')}`), reload: false };
  const count = typeof d.deleted === 'number' ? tr(` (${d.deleted} messages removed)`, `（已移除 ${d.deleted} 条消息）`) : '';
  if (d.new_head) return { text: tr(`Deleted the branch${count}; switched to another branch.`, `已删除分支${count}；已切换到另一个分支。`), reload: true };
  return { text: tr(`Deleted the branch${count}.`, `已删除分支${count}。`), reload: false };
}
