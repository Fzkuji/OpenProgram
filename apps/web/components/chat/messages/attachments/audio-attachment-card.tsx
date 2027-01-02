"use client";

/**
 * Structured audio attachment cards for user bubbles.
 *
 * Renders a native HTML5 audio player alongside live transcription status,
 * progress, collapsible transcript drawer (`MotionDrawer` + `MorphLabel`),
 * privacy-consent actions (`allow_cloud_once` / `/api/voice/cloud-consent`),
 * and retry controls.
 */
import { useEffect, useRef, useState } from "react";
import { ChevronDown, FileAudio, Mic, RotateCcw, ShieldAlert } from "lucide-react";

import { Badge } from "@/components/ui/badge";
import { Button } from "@/components/ui/button";
import { MorphLabel, MotionDrawer } from "@/components/ui/disclosure-motion";
import { Spinner } from "@/components/ui/spinner";
import { formatAudioDuration, mergeAudioAttachmentList } from "@/lib/chat/transcript/model/audio-attachments";
import type { AudioAttachment } from "@/lib/chat/transcript/model/rows";
import { formatBytes } from "@/lib/files/archive";
import { absRawFileUrl } from "@/lib/files/files-shared";
import { useTranslation } from "@/lib/i18n";
import { HttpError, jsonFetch } from "@/lib/net/fetch-client";
import { selectRow, useSessionStore } from "@/lib/session-store";

interface TranscribeResponse {
  public_attachment?: AudioAttachment;
  error?: string;
}

const KNOWN_CLOUD_PROVIDERS = new Set(["openai", "groq", "elevenlabs"]);

function patchRowAudio(sessionId: string, msgId: string, updated: AudioAttachment): void {
  const store = useSessionStore.getState();
  const row = selectRow(sessionId, msgId)(store);
  if (!row) return;
  const next = mergeAudioAttachmentList(row.audioAttachments, updated);
  store.applyLocalChange(sessionId, {
    kind: "local_patch",
    rowId: msgId,
    fields: { audioAttachments: next },
  });
}

function parseAttachmentFromError(err: unknown): AudioAttachment | null {
  if (!(err instanceof HttpError) || !err.body) return null;
  try {
    const parsed = JSON.parse(err.body) as TranscribeResponse;
    if (parsed?.public_attachment?.attachmentId) {
      return parsed.public_attachment;
    }
  } catch {
    /* ignore non-JSON body */
  }
  return null;
}

export function AudioAttachmentCard({
  attachment,
  sessionId,
  msgId,
}: {
  attachment: AudioAttachment;
  sessionId?: string | null;
  msgId?: string;
}) {
  const { text } = useTranslation();
  const tx = attachment.transcription ?? {};
  const status = tx.status ?? "pending";
  const isVoice = attachment.kind === "voice";
  const [transcriptOpen, setTranscriptOpen] = useState(
    () => isVoice && status === "completed" && Boolean(tx.text?.trim()),
  );
  const [busy, setBusy] = useState(false);
  const [actionError, setActionError] = useState("");
  const inFlightRef = useRef(false);
  const mountedRef = useRef(true);
  const userToggledRef = useRef(false);
  const prevStatusRef = useRef(status);

  useEffect(() => {
    mountedRef.current = true;
    return () => {
      mountedRef.current = false;
    };
  }, []);

  useEffect(() => {
    const prev = prevStatusRef.current;
    prevStatusRef.current = status;
    if (
      isVoice
      && !userToggledRef.current
      && (prev === "pending" || prev === "transcribing")
      && status === "completed"
      && Boolean(tx.text?.trim())
    ) {
      setTranscriptOpen(true);
    }
  }, [isVoice, status, tx.text]);

  const audioUrl = attachment.path ? absRawFileUrl(attachment.path, sessionId ?? undefined) : "";
  const durationLabel = formatAudioDuration(attachment.durationMs);
  const sizeLabel = typeof attachment.sizeBytes === "number" && attachment.sizeBytes > 0
    ? formatBytes(attachment.sizeBytes)
    : "";
  const metaParts = [
    durationLabel,
    sizeLabel,
    tx.language && tx.language !== "auto" ? tx.language.toUpperCase() : "",
  ].filter(Boolean);

  const canAct = Boolean(sessionId && attachment.attachmentId && !busy);
  const providerSlug = (tx.service || "").trim().toLowerCase();
  const canConsentProvider = status === "blocked_by_privacy"
    && tx.errorCode === "cloud_consent_required"
    && KNOWN_CLOUD_PROVIDERS.has(providerSlug);

  async function executeTranscribe(options: { force?: boolean; allow_cloud_once?: boolean }) {
    if (!sessionId || !attachment.attachmentId) return;
    try {
      const url = `/api/sessions/${encodeURIComponent(sessionId)}/audio/${encodeURIComponent(attachment.attachmentId)}/transcribe`;
      const result = await jsonFetch<TranscribeResponse>(url, {
        method: "POST",
        body: JSON.stringify({
          force: options.force ?? true,
          allow_cloud_once: options.allow_cloud_once ?? false,
        }),
      });
      if (result.public_attachment && msgId) {
        patchRowAudio(sessionId, msgId, result.public_attachment);
        if (mountedRef.current && result.public_attachment.transcription?.status === "completed") {
          setTranscriptOpen(true);
        }
      }
    } catch (err) {
      const fromError = parseAttachmentFromError(err);
      if (fromError && msgId) {
        patchRowAudio(sessionId, msgId, fromError);
      } else if (mountedRef.current) {
        setActionError(err instanceof Error ? err.message : text("Transcription request failed.", "转写请求失败。"));
      }
    }
  }

  async function requestTranscribe(options: { force?: boolean; allow_cloud_once?: boolean }) {
    if (!sessionId || !attachment.attachmentId || inFlightRef.current) return;
    inFlightRef.current = true;
    setBusy(true);
    setActionError("");
    try {
      await executeTranscribe(options);
    } finally {
      inFlightRef.current = false;
      if (mountedRef.current) setBusy(false);
    }
  }

  async function allowProviderAlways() {
    if (!providerSlug || !sessionId || !attachment.attachmentId || inFlightRef.current) return;
    inFlightRef.current = true;
    setBusy(true);
    setActionError("");
    try {
      await jsonFetch<{ ok?: boolean }>("/api/voice/cloud-consent", {
        method: "POST",
        body: JSON.stringify({ provider: providerSlug }),
      });
      await executeTranscribe({ force: true, allow_cloud_once: false });
    } catch (err) {
      if (mountedRef.current) {
        setActionError(err instanceof Error ? err.message : text("Could not save consent.", "无法保存授权设置。"));
      }
    } finally {
      inFlightRef.current = false;
      if (mountedRef.current) setBusy(false);
    }
  }

  const progressText = (() => {
    const parts: string[] = [];
    if (typeof tx.chunkIndex === "number" && typeof tx.chunkTotal === "number" && tx.chunkTotal > 1) {
      parts.push(`${tx.chunkIndex}/${tx.chunkTotal}`);
    }
    if (typeof tx.progress === "number" && Number.isFinite(tx.progress) && tx.progress > 0 && tx.progress < 1) {
      parts.push(`${Math.round(tx.progress * 100)}%`);
    }
    return parts.join(" · ");
  })();

  const title = isVoice
    ? text("Voice message", "语音消息")
    : (attachment.filename || text("Audio attachment", "音频附件"));

  return (
    <div
      className="user-audio-card"
      data-audio-id={attachment.attachmentId}
      data-audio-status={status}
    >
      <div className="user-audio-header">
        <span className="user-audio-icon" aria-hidden="true">
          {isVoice ? <Mic size={16} /> : <FileAudio size={16} />}
        </span>
        <div className="user-audio-heading">
          <span className="user-audio-title">{title}</span>
          {metaParts.length > 0 ? (
            <span className="user-audio-meta">{metaParts.join(" · ")}</span>
          ) : null}
        </div>
        {status === "completed" && tx.engine ? (
          <Badge variant="default">{tx.engine}</Badge>
        ) : null}
      </div>

      {audioUrl ? (
        <audio
          className="user-audio-player"
          controls
          preload="metadata"
          src={audioUrl}
          aria-label={attachment.filename || title}
        />
      ) : null}

      {status === "pending" || status === "transcribing" || busy ? (
        <div className="user-audio-status" role="status">
          <Spinner variant="ring" />
          <span>
            {text("Transcribing…", "正在转写…")}
            {progressText ? ` (${progressText})` : ""}
          </span>
        </div>
      ) : null}

      {!busy && status === "completed" ? (
        <div className="user-audio-transcript-section">
          <div className="user-audio-controls">
            <Button
              type="button"
              variant="ghost"
              size="xs"
              aria-expanded={transcriptOpen}
              onClick={() => {
                userToggledRef.current = true;
                setTranscriptOpen((open) => !open);
              }}
            >
              <MorphLabel
                text={transcriptOpen ? text("Hide transcript", "收起转写") : text("Show transcript", "展开转写")}
              />
              <ChevronDown
                size={14}
                aria-hidden="true"
                className="op-disclosure-chev"
                data-open={transcriptOpen ? "true" : undefined}
              />
            </Button>
            {sessionId && attachment.attachmentId ? (
              <Button
                type="button"
                variant="ghost"
                size="xs"
                disabled={!canAct}
                onClick={() => void requestTranscribe({ force: true })}
              >
                <RotateCcw size={12} aria-hidden="true" />
                {text("Re-transcribe", "重新转写")}
              </Button>
            ) : null}
          </div>
          <MotionDrawer open={transcriptOpen}>
            <p className="user-audio-transcript-text">
              {tx.text || text("(Empty transcript)", "（转写结果为空）")}
            </p>
          </MotionDrawer>
        </div>
      ) : null}

      {!busy && status === "blocked_by_privacy" ? (
        <div className="user-audio-notice" role="status">
          <div className="user-audio-notice-copy">
            <ShieldAlert size={14} aria-hidden="true" />
            <span>
              {tx.errorMessage || text(
                "Cloud transcription is blocked by your privacy policy.",
                "当前语音隐私策略阻止了云端转写。",
              )}
            </span>
          </div>
          <div className="user-audio-actions">
            {canConsentProvider && sessionId && attachment.attachmentId ? (
              <>
                <Button
                  type="button"
                  variant="elevated"
                  size="xs"
                  disabled={!canAct}
                  onClick={() => void requestTranscribe({ force: true, allow_cloud_once: true })}
                >
                  {text("Allow once", "仅本次允许")}
                </Button>
                <Button
                  type="button"
                  variant="elevated"
                  size="xs"
                  disabled={!canAct}
                  onClick={() => void allowProviderAlways()}
                >
                  {text(`Always allow ${tx.service}`, `始终允许 ${tx.service}`)}
                </Button>
              </>
            ) : null}
            <Button asChild variant="ghost" size="xs">
              <a href="/settings/voice">{text("Voice settings", "语音设置")}</a>
            </Button>
          </div>
        </div>
      ) : null}

      {!busy && (status === "failed" || status === "cancelled") ? (
        <div className="user-audio-notice" role="status">
          <span>
            {tx.errorMessage || (status === "cancelled"
              ? text("Transcription cancelled.", "语音转写已取消。")
              : text("Audio transcription failed.", "语音转写失败。"))}
          </span>
          {sessionId && attachment.attachmentId ? (
            <div className="user-audio-actions">
              <Button
                type="button"
                variant="elevated"
                size="xs"
                disabled={!canAct}
                onClick={() => void requestTranscribe({ force: true })}
              >
                <RotateCcw size={12} aria-hidden="true" />
                {text("Retry", "重试")}
              </Button>
            </div>
          ) : null}
        </div>
      ) : null}

      {!busy && status === "silent" ? (
        <div className="user-audio-notice" role="status">
          <span>{text("No speech detected in this recording.", "录音中未检测到有效语音。")}</span>
          {sessionId && attachment.attachmentId ? (
            <div className="user-audio-actions">
              <Button
                type="button"
                variant="ghost"
                size="xs"
                disabled={!canAct}
                onClick={() => void requestTranscribe({ force: true })}
              >
                <RotateCcw size={12} aria-hidden="true" />
                {text("Retry", "重试")}
              </Button>
            </div>
          ) : null}
        </div>
      ) : null}

      {!busy && status === "skipped" ? (
        <div className="user-audio-notice" role="status">
          <span>{text("Saved as file without automatic transcription.", "已保留音频文件，未自动转写。")}</span>
          {sessionId && attachment.attachmentId ? (
            <div className="user-audio-actions">
              <Button
                type="button"
                variant="elevated"
                size="xs"
                disabled={!canAct}
                onClick={() => void requestTranscribe({ force: true })}
              >
                {text("Transcribe", "转写")}
              </Button>
            </div>
          ) : null}
        </div>
      ) : null}

      {actionError ? (
        <p className="user-audio-error" role="alert">{actionError}</p>
      ) : null}
    </div>
  );
}

export function AudioAttachmentList({
  items,
  sessionId,
  msgId,
}: {
  items?: readonly AudioAttachment[];
  sessionId?: string | null;
  msgId?: string;
}) {
  if (!items || items.length === 0) return null;
  return (
    <div className="user-audio-list">
      {items.map((attachment, index) => (
        <AudioAttachmentCard
          key={attachment.attachmentId || `${attachment.path || attachment.filename || "audio"}-${index}`}
          attachment={attachment}
          sessionId={sessionId}
          msgId={msgId}
        />
      ))}
    </div>
  );
}
