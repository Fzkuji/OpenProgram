/** The line that says the disk is almost full, read when the terminal connects and when a turn begins or ends. */
import { useEffect, useState } from 'react';
import { workerJson } from '../../utils/workerApi.js';
import type { BackendClient } from '../../ws/client.js';
import { tr } from '../../i18n.js';

export interface Disk { free: number; total: number; level: 'ok' | 'low' | 'full' }

const GB = 1024 ** 3;
const freeText = (bytes: number) => (bytes >= GB ? `${(bytes / GB).toFixed(1)} GB` : `${Math.floor(bytes / 1024 ** 2)} MB`);

export const diskLine = ({ free, total }: Disk): string => tr(`${freeText(free)} free of ${freeText(total)}`, `可用 ${freeText(free)}，共 ${freeText(total)}`);

export function lowDiskText(disk: Partial<Disk> | null): string {
  if (!disk || disk.free === undefined || (disk.level !== 'low' && disk.level !== 'full')) return '';
  return disk.level === 'full'
    ? tr(`The disk is full (${freeText(disk.free)} free): no message can be sent · /storage shows what uses it`, `磁盘已满（可用 ${freeText(disk.free)}），无法发送消息 · /storage 可查看占用情况`)
    : tr(`The disk is almost full (${freeText(disk.free)} free) · /storage shows what uses it`, `磁盘即将用尽（可用 ${freeText(disk.free)}） · /storage 可查看占用情况`);
}

export function useLowDisk(client: BackendClient, turnIsActive: boolean, panelIsOpen: boolean): string {
  const [line, setLine] = useState('');
  useEffect(() => {
    if (panelIsOpen) return undefined;      // read again once it closes: something may have been cleared
    const controller = new AbortController();
    const read = () => {
      workerJson<Partial<Disk>>('/api/storage/disk', { signal: controller.signal }).then(
        (disk) => { if (!controller.signal.aborted) setLine(lowDiskText(disk)); },
        () => { /* the next turn or connection reads again */ },
      );
    };
    let connected = client.getState() === 'connected';
    if (connected) read();
    const off = client.onState((state) => {
      if (state === 'connected' && !connected) read();
      connected = state === 'connected';
    });
    return () => { controller.abort(); off(); };
  }, [client, turnIsActive, panelIsOpen]);
  return line;
}
