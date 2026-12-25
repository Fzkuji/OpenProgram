"use client";

/**
 * Remove one of my devices from all of them, in one question. "I lost it"
 * opens what else to think of: the devices it had added, each to be removed
 * with it, and the computers somebody may have used through it.
 */
import { useState } from "react";

import { Checkbox } from "@/components/ui/checkbox";
import { ConfirmDialog } from "@/components/ui/confirm-dialog";
import { MotionDrawer } from "@/components/ui/disclosure-motion";
import { useTranslation } from "@/lib/i18n";
import { deviceName, type MyDevice } from "@/lib/my-devices/store";

export function RemoveDeviceDialog({
  device,
  devices,
  onRemove,
  onCancel,
}: {
  device: MyDevice;
  devices: MyDevice[];
  /** ``also``: the keys of the devices it had added that go with it. */
  onRemove: (lost: boolean, also: string[]) => void;
  onCancel: () => void;
}) {
  const { text } = useTranslation();
  const [lost, setLost] = useState(false);
  const [also, setAlso] = useState<string[]>([]);
  const brought = devices.filter((other) => other.in && !other.here && other.key !== device.key
    && (other.added?.by === device.key || other.added?.on === device.key));
  return (
    <ConfirmDialog
      title={text(`Remove ${device.name} from all your devices?`, `从你的所有设备中移除 ${device.name}？`)}
      description={text(
        "It can no longer open any of them, and they can no longer open it. Nothing on it is deleted.",
        "它不能再打开你的其他设备，它们也不能再打开它。它上面的内容不会被删除。",
      )}
      confirmLabel={text("Remove", "移除")}
      destructive
      onConfirm={() => onRemove(lost, lost ? also : [])}
      onCancel={onCancel}
    >
      <div className="flex flex-col text-fs-base">
        <label className="flex items-center gap-2">
          <Checkbox checked={lost} onCheckedChange={(on) => setLost(on === true)} />
          {text("I lost it", "我把它弄丢了")}
        </label>
        <MotionDrawer open={lost}>
          <div className="flex flex-col gap-3 pt-3">
            {brought.length ? (
              <div className="flex flex-col gap-2">
                <p className="text-text-muted">
                  {text("It had added these. Tick any that is not yours.", "下面的设备是它添加的。不是你的请勾选，一起移除。")}
                </p>
                {brought.map((other) => (
                  <label key={other.key} className="flex min-w-0 items-center gap-2">
                    <Checkbox
                      checked={also.includes(other.key)}
                      onCheckedChange={(on) => setAlso(on === true ? [...also, other.key] : also.filter((key) => key !== other.key))}
                    />
                    <span className="truncate">
                      {text(
                        `${other.name}, added on ${deviceName(devices, other.added?.on, text)}`,
                        `${other.name}，在 ${deviceName(devices, other.added?.on, text)} 上添加`,
                      )}
                    </span>
                  </label>
                ))}
              </div>
            ) : null}
            <p className="text-text-muted">
              {text(
                "If someone could run something on a computer with it, remove that computer too and pair it again.",
                "如果有人可能用它在某台电脑上运行过东西，把那台电脑也移除，再重新配对。",
              )}
            </p>
          </div>
        </MotionDrawer>
      </div>
    </ConfirmDialog>
  );
}
