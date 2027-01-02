"use client";

/**
 * Multi-Agent Rooms overview header inside the Right Sidebar `Activity` view.
 *
 * Keeps the cold `Activity` shell minimal (reusing `SectionHeader`, `Button`,
 * and `SolarIcon` already present in `RunningPanel`) and lazy-loads
 * `rooms-detail.tsx` only when a Multi-Agent Room exists or the reader opens
 * `+ New Room` / `+ Add Member`.
 */
import { lazy, memo, Suspense, useState } from "react";

import { SectionHeader } from "@/components/sidebar/sessions/section-header";
import { SolarIcon } from "@/components/solar-icons";
import { Button } from "@/components/ui/button";
import { useTranslation } from "@/lib/i18n";
import { useMultiAgentRooms } from "@/lib/rooms/use-rooms";

const RoomsDetail = lazy(() => import("./rooms-detail"));

export interface RoomsSectionProps {
  active: boolean;
  sessionId: string | null;
  projectId?: string | null;
  collapsed: boolean;
  onToggleCollapse: () => void;
  onOpenMember: (destSessionId: string, branchHead?: string | null, split?: boolean) => void;
  sectionHeaderClassName?: string;
}

export const RoomsSection = memo(function RoomsSection({
  active,
  sessionId,
  projectId,
  collapsed,
  onToggleCollapse,
  onOpenMember,
  sectionHeaderClassName,
}: RoomsSectionProps) {
  const { text } = useTranslation();
  const {
    available,
    rooms,
    selectedRoomId,
    setSelectedRoomId,
    activeRoom,
    busyAction,
    error,
    clearError,
    createRoom,
    addMember,
    removeMember,
    postMessage,
    createWorkItem,
    updateWorkItem,
  } = useMultiAgentRooms({ active, sessionId, projectId });

  const [createOpen, setCreateOpen] = useState(false);
  const [addMemberOpen, setAddMemberOpen] = useState(false);

  const hasRooms = rooms.length > 0;
  if (!available && !hasRooms && !createOpen && !addMemberOpen) {
    return null;
  }
  const showBody = hasRooms && !collapsed;
  const shouldMountDetail = showBody || createOpen || addMemberOpen;
  const headerName = hasRooms
    ? text(`Rooms · ${rooms.length}`, `协作空间 · ${rooms.length}`)
    : text("Rooms", "协作空间");

  return (
    <div className="group/sec" data-rooms-section="">
      <SectionHeader
        name={headerName}
        className={sectionHeaderClassName}
        collapsible={hasRooms}
        collapsed={hasRooms ? collapsed : false}
        onToggle={() => {
          if (hasRooms) onToggleCollapse();
        }}
        actions={
          <div className="flex items-center gap-1">
            {activeRoom ? (
              <Button
                type="button"
                variant="ghost"
                size="icon-xs"
                aria-label={text("Add member to room", "向协作空间添加成员")}
                data-tip={text("Add member", "添加成员")}
                onClick={() => {
                  clearError();
                  setAddMemberOpen(true);
                }}
              >
                <SolarIcon name="user-rounded" size={12} motionPreset="none" />
              </Button>
            ) : null}
            <Button
              type="button"
              variant="ghost"
              size={hasRooms ? "icon-xs" : "xs"}
              aria-label={text("New Room", "新建协作空间")}
              data-tip={hasRooms ? text("New Room", "新建协作空间") : undefined}
              onClick={() => {
                clearError();
                setCreateOpen(true);
              }}
            >
              <SolarIcon name="add-circle" size={12} motionPreset="none" />
              {!hasRooms ? <span>{text("New Room", "新建空间")}</span> : null}
            </Button>
          </div>
        }
      />

      {shouldMountDetail ? (
        <Suspense fallback={null}>
          <RoomsDetail
            showBody={showBody}
            sessionId={sessionId}
            projectId={projectId}
            rooms={rooms}
            selectedRoomId={selectedRoomId}
            setSelectedRoomId={setSelectedRoomId}
            activeRoom={activeRoom}
            busyAction={busyAction}
            error={error}
            createOpen={createOpen}
            setCreateOpen={setCreateOpen}
            addMemberOpen={addMemberOpen}
            setAddMemberOpen={setAddMemberOpen}
            createRoom={createRoom}
            addMember={addMember}
            removeMember={removeMember}
            postMessage={postMessage}
            createWorkItem={createWorkItem}
            updateWorkItem={updateWorkItem}
            onOpenMember={onOpenMember}
          />
        </Suspense>
      ) : null}
    </div>
  );
});

export default RoomsSection;
