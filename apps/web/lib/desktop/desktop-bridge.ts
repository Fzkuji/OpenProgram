// Public desktop bridge API. Implementations are grouped by responsibility.

export type {
  DesktopBrowserDataApi,
  DesktopBrowserImportApi,
  DesktopBrowserImportBookmark,
  DesktopBrowserImportProfile,
  DesktopBrowserImportResult,
  DesktopBrowserImportSource,
  DesktopContextMenuItem,
  DesktopDownloadEntry,
  DesktopDownloadsApi,
  DesktopHistoryApi,
  DesktopHistoryEntry,
  DesktopMainMenuApi,
  DesktopNativeMenuApi,
  DesktopTerminalApi,
  DesktopThemeApi,
  DesktopUpdateApi,
  DesktopUpdateRelease,
  DesktopUpdateState,
  DesktopVisibleWebView,
  DesktopWebTabApi,
  DesktopWebTabBounds,
  DesktopWebTabFindResult,
  DesktopWebTabState,
} from "@/lib/desktop/desktop-bridge-types";

export type {
  DesktopTabTransferApi,
  DesktopTransferReceipt,
} from "@/lib/desktop/desktop-transfer-types";
export {
  type DesktopReopenState,
  type DesktopBridge,
  type QuickEntryAppContext,
  type QuickEntryDeliverPayload,
  type DesktopQuickEntryApi,
  desktopBridge,
} from "./bridge/bridge-api";
export {
  registerVisibleWebTabBounds,
  removeVisibleWebTabBounds,
  setFloatingWebTab,
  setWebTabReady,
  isWebTabReady,
  waitForWebTabReady,
  setDesktopSplitLayoutAvailable,
  isDesktopSplitLayoutAvailable,
  ensureWebView,
} from "./bridge/bridge-state";
export {
  displayPathOf,
  reconcileRestoredWebUrl,
  restoreRetainedWebViews,
  retryRestoreWebTab,
  wakeShownWebViews,
  webViewWanted,
  destroyStaleWebViews,
} from "./bridge/bridge-restoration";
export {
  desktopTerminalId,
  destroyStaleTerminals,
} from "./bridge/bridge-terminals";
export {
  installDesktopMenuHandlers,
} from "./bridge/bridge-menu";
export {
  subscribeWebTabPopups,
} from "./bridge/bridge-events";
export {
  visibleWebTab,
  finalizeWebTabPreview,
  finalizeBoundWebTabActivation,
  type TurnSurfaceRef,
  type TurnWindowRef,
  type BrowserPageInventoryItem,
  type BrowserPageInventoryTabEntry,
  type BrowserPageInventorySnapshot,
  browserPageInventory,
  surfaceRefForChat,
  surfaceOriginForChat,
  restorePriorActiveTabAfterFailedWebOpen,
  closeAgentWebTabResult,
} from "./bridge/bridge-surfaces";
export {
  type AcceptedTransfer,
  acceptedTransfers,
  serializeWebViewBookkeeping,
  applyWebViewBookkeeping,
  forgetTransferredWebView,
  transferRecoveryHandlers,
  placementForDropIntent,
  buildTransferPayload,
  stageIncomingTransfer,
  handleRemoveSource,
  handleUndoDestination,
  handleTransferCommitted,
  handleTransferRolledBack,
  handleTransferRejected,
  handleFinalizeOrphaned,
  installTabTransferHandlers,
  finalizeOrphanTransferJournal,
  recoverPendingTabTransfers,
} from "./bridge/bridge-transfer";
