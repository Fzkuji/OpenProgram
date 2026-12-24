/** What has to be done before this process ends, by a key or by a signal, and what is written after it. */
type Task = () => Promise<void>;

const tasks = new Set<Task>();
let notice = '';

export function beforeExit(task: Task): () => void {
  tasks.add(task);
  return () => { tasks.delete(task); };
}

/** Run them side by side; resolves when all ended or after `limitMs`. */
export async function runExitTasks(limitMs: number): Promise<void> {
  if (!tasks.size) return;
  const limit = new Promise<void>((resolve) => { setTimeout(resolve, limitMs).unref?.(); });
  await Promise.race([Promise.allSettled([...tasks].map((task) => task())).then(() => undefined), limit]);
}

/** A line for the shell, written once the terminal UI has left the screen. */
export function setExitNotice(text: string): void { notice = text; }
export const exitNotice = (): string => notice;
