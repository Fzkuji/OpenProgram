"use client";

import { useCallback, useEffect, useMemo, useRef } from "react";
import { useTranslation } from "@/lib/i18n";
import type { FoundPlace } from "@/lib/documents/editor-selection";
import { Command, CommandItem, CommandList } from "@/components/ui/command";
import { Popover, PopoverAnchor, PopoverContent, PopoverDescription, PopoverTitle } from "@/components/ui/popover";
import placeStyles from "../preview/document-places.module.css";
import { PlaceRequest, type DocumentRequests } from "../preview/place-request";

/** Over the editor: the field for the request at the place that was found, or the places to choose from. */
export function PointedPlace({ places, at, requests, onChoose, onClose, onContent }: {
  places: FoundPlace[];
  /** Null while it has to be chosen. */
  at: FoundPlace | null;
  requests: DocumentRequests;
  onChoose: (place: FoundPlace) => void; onClose: () => void;
  /** The place is picked in the content without its layout. */
  onContent: () => void;
}) {
  const { text } = useTranslation();
  // The editor has another origin, so where the selection is on the screen is not known: the field stands in its corner.
  const corner = useRef<HTMLDivElement>(null);
  const list = useRef<HTMLDivElement>(null);
  const editor = useRef<HTMLIFrameElement | null>(null);
  useEffect(() => { editor.current = corner.current?.parentElement?.querySelector<HTMLIFrameElement>("[data-office-editor] iframe") ?? null; }, []);
  const anchor = useCallback(() => corner.current?.getBoundingClientRect() ?? null, []);
  const virtual = useMemo(() => ({ current: { getBoundingClientRect: () => anchor() ?? new DOMRect() } }), [anchor]);
  const back = () => editor.current?.focus();
  const one = places.length === 1;
  const title = one ? text("Is this the place?", "是这里吗？") : text("Which place is meant?", "指的是哪一处？");
  return <>
    <div ref={corner} aria-hidden="true" className="pointer-events-none absolute top-2 right-3 h-0 w-80 max-w-[calc(100%-24px)]" />
    {at ? <PlaceRequest at={at} anchor={anchor} bounds={anchor} writing onWriting={(open) => { if (!open) onClose(); }}
      onDone={onClose} onClosed={back} elsewhere={onContent} requests={requests} />
      : <Popover open onOpenChange={(open) => { if (!open) onClose(); }}>
        <PopoverAnchor virtualRef={virtual} />
        <PopoverContent align="start" collisionPadding={12} hideWhenDetached={false} className="w-80 max-w-[calc(100vw-24px)]" aria-label={title}
          onOpenAutoFocus={(event) => { event.preventDefault(); list.current?.focus(); }}
          onCloseAutoFocus={(event) => { event.preventDefault(); if (document.activeElement === document.body) back(); }}>
          <PopoverTitle>{title}</PopoverTitle>
          <PopoverDescription>{one ? text("What is selected could not be found in the file for certain.", "无法在文件中确定选中的内容。")
            : text("More than one place fits. A request is about one.", "有多处符合。一次请求只针对一处。")}</PopoverDescription>
          <Command ref={list} label={title} className="h-auto bg-transparent p-0">
            <CommandList>
              {places.map((place) => <CommandItem key={place.place} value={place.place} onSelect={() => onChoose(place)}>
                <span className="flex min-w-0 flex-col gap-0.5">
                  <span>{text(place.label[0], place.label[1])} <span className="text-fs-xs text-(--text-muted)">{place.place}</span></span>
                  <span className={placeStyles.candidate}>{place.words.trim() || text("(empty)", "（空）")}</span>
                  {place.before || place.after ? <span className={placeStyles.beside}>{[
                    place.before && text(`After “${place.before}”`, `在“${place.before}”之后`), place.after && text(`Before “${place.after}”`, `在“${place.after}”之前`),
                  ].filter(Boolean).join(text(". ", "，"))}</span> : null}
                </span>
              </CommandItem>)}
              <CommandItem value="another place" onSelect={onContent}>{text("Another place…", "其他位置…")}</CommandItem>
            </CommandList>
          </Command>
        </PopoverContent>
      </Popover>}
  </>;
}
