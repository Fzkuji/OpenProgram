"use client";

/** The pull request window of the git menu (../chips/git-chip.tsx). */
import { Dialog, DialogContent, DialogDescription, DialogTitle } from "@/components/ui/dialog";
import { openSession } from "@/lib/tabs/navigation/open-session";

import { PullRequestsView, type PullRequestsProps } from "./pull-requests-view";

export function PullRequestsDialog({ onClose, ...props }: Omit<PullRequestsProps, "onOpenSession"> & { onClose: () => void }) {
  return (
    <Dialog open onOpenChange={(next) => { if (!next) onClose(); }}>
      <DialogContent
        className="flex max-h-[calc(100dvh-2rem)] flex-col sm:max-h-[80vh] sm:max-w-[720px]"
        // Escape in a comment on a line gives up that comment, not the window.
        onEscapeKeyDown={(event) => { if ((event.target as Element | null)?.closest?.("[data-line-comment]")) event.preventDefault(); }}
      >
        <PullRequestsView
          {...props}
          onOpenSession={(sessionId) => { onClose(); openSession(sessionId); }}
          Title={DialogTitle}
          Description={DialogDescription}
          // The dialog's close button.
          actions={<span className="w-[28px] shrink-0" aria-hidden="true" />}
        />
      </DialogContent>
    </Dialog>
  );
}
