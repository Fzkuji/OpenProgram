import React, {
  type MutableRefObject,
  type ReactNode,
  useCallback,
  useEffect,
  useLayoutEffect,
  useRef,
  useState,
} from 'react';
import {
  Box,
  ScrollBox,
  type ScrollBoxHandle,
  Text,
  useStdin,
  useTerminalSize,
} from '../runtime/index.js';
import { useColors } from '../theme/ThemeProvider.js';
import { tr } from '../i18n.js';

export interface TranscriptViewportProps {
  children: ReactNode;
  scrollRef?: MutableRefObject<ScrollBoxHandle | null>;
  stickyBottom?: boolean;
  /** Reads the messages before the first one; absent when there are none. */
  readOlder?: () => void;
  /** Grows when older messages were put before the first one. */
  olderPages?: number;
}

type InputEventLike = {
  input: string;
  key: {
    wheelUp: boolean;
    wheelDown: boolean;
    pageUp: boolean;
    pageDown: boolean;
    home: boolean;
    end: boolean;
    ctrl: boolean;
  };
  stopImmediatePropagation: () => void;
};

interface ScrollIndicator {
  scrolledUp: boolean;
  linesBelow: number;
}

function readScrollIndicator(scroll: ScrollBoxHandle | null): ScrollIndicator {
  if (!scroll) return { scrolledUp: false, linesBelow: 0 };
  const maxScroll = Math.max(0, scroll.getScrollHeight() - scroll.getViewportHeight());
  const effectiveTop = Math.max(0, Math.min(maxScroll, scroll.getScrollTop() + scroll.getPendingDelta()));
  const linesBelow = Math.max(0, maxScroll - effectiveTop);
  const scrolledUp = !scroll.isSticky() && linesBelow > 0;
  return { scrolledUp, linesBelow: scrolledUp ? linesBelow : 0 };
}

export const TranscriptViewport: React.FC<TranscriptViewportProps> = ({
  children,
  scrollRef,
  stickyBottom = false,
  readOlder,
  olderPages = 0,
}) => {
  const colors = useColors();
  const localRef = useRef<ScrollBoxHandle | null>(null);
  const [scrollHandle, setScrollHandle] = useState<ScrollBoxHandle | null>(null);
  const [indicator, setIndicator] = useState<ScrollIndicator>({ scrolledUp: false, linesBelow: 0 });
  const { inputEmitter, setRawMode } = useStdin();
  const { rows, columns } = useTerminalSize();

  const setRef = useCallback((handle: ScrollBoxHandle | null) => {
    localRef.current = handle;
    setScrollHandle(handle);
    if (scrollRef) scrollRef.current = handle;
  }, [scrollRef]);

  const syncIndicator = useCallback(() => {
    const next = readScrollIndicator(localRef.current);
    setIndicator((prev) =>
      prev.scrolledUp === next.scrolledUp && prev.linesBelow === next.linesBelow ? prev : next,
    );
  }, []);

  // Home goes to the first message, so it stays at the top while older ones arrive.
  const isAtStart = useRef(false);
  const readOlderRef = useRef(readOlder);
  readOlderRef.current = readOlder;
  /** Older messages are read once less than a screen of them is left above. */
  const readNearTop = useCallback(() => {
    const scroll = localRef.current;
    const height = scroll?.getViewportHeight();
    if (!scroll || !height || !readOlderRef.current) return;
    const top = scroll.isSticky()
      ? scroll.getFreshScrollHeight() - height
      : scroll.getScrollTop() + scroll.getPendingDelta();
    if (top < height) readOlderRef.current();
  }, []);

  useEffect(() => {
    if (!scrollHandle) return;
    const moved = () => { syncIndicator(); readNearTop(); };
    moved();
    return scrollHandle.subscribe(moved);
  }, [scrollHandle, syncIndicator, readNearTop]);

  useEffect(() => {
    syncIndicator();
    readNearTop();
  });

  // The rows in view stay where they are when older ones come before them.
  const shownPages = useRef(olderPages);
  const contentHeight = useRef(0);
  useLayoutEffect(() => {
    const scroll = localRef.current;
    const isPrepended = olderPages !== shownPages.current;
    shownPages.current = olderPages;
    const height = scroll?.getFreshScrollHeight() ?? 0;
    const added = height - contentHeight.current;
    contentHeight.current = height;
    if (!isPrepended || !scroll || scroll.isSticky()) return;
    if (isAtStart.current) {
      scroll.scrollTo(0);
      return;
    }
    const pending = scroll.getPendingDelta();
    scroll.scrollTo(scroll.getScrollTop() + added);
    if (pending) scroll.scrollBy(pending);
  });

  const runScroll = (
    apply: (scroll: ScrollBoxHandle) => void,
    event: { stopImmediatePropagation: () => void },
  ) => {
    const scroll = localRef.current;
    if (!scroll) return;
    isAtStart.current = false;
    apply(scroll);
    event.stopImmediatePropagation();
  };

  const handleScrollInput = useCallback((event: InputEventLike) => {
    const { input, key } = event;
    const scroll = localRef.current;
    if (!scroll) return;

    const viewportHeight = Math.max(1, scroll.getViewportHeight() || rows - 3);
    if (key.wheelUp) {
      runScroll((s) => s.scrollBy(-3), event);
      return;
    }
    if (key.wheelDown) {
      runScroll((s) => s.scrollBy(3), event);
      return;
    }
    if (key.pageUp) {
      runScroll((s) => s.scrollBy(-Math.max(1, viewportHeight - 2)), event);
      return;
    }
    if (key.pageDown) {
      runScroll((s) => s.scrollBy(Math.max(1, viewportHeight - 2)), event);
      return;
    }
    if (key.ctrl && input === 'u') {
      runScroll((s) => s.scrollBy(-Math.max(1, Math.floor(viewportHeight / 2))), event);
      return;
    }
    if (key.ctrl && input === 'd') {
      runScroll((s) => s.scrollBy(Math.max(1, Math.floor(viewportHeight / 2))), event);
      return;
    }
    if (key.home || (key.ctrl && input === 'g')) {
      runScroll((s) => { isAtStart.current = true; s.scrollTo(0); }, event);
      return;
    }
    if (key.end || (key.ctrl && input === 'G')) {
      runScroll((s) => s.scrollToBottom(), event);
    }
  }, [rows]);

  useLayoutEffect(() => {
    setRawMode(true);
    return () => setRawMode(false);
  }, [setRawMode]);

  useLayoutEffect(() => {
    inputEmitter.prependListener('input', handleScrollInput);
    return () => {
      inputEmitter.removeListener('input', handleScrollInput);
    };
  }, [handleScrollInput, inputEmitter]);

  return (
    <Box flexDirection="column" flexGrow={1} flexShrink={1}>
      <ScrollBox
        ref={setRef}
        flexDirection="column"
        flexGrow={1}
        flexShrink={1}
        stickyScroll={stickyBottom}
      >
        {children}
      </ScrollBox>
      {indicator.scrolledUp ? (
        <Box justifyContent="flex-end" paddingX={1} flexShrink={0}>
          <Box
            backgroundColor={colors.surface.raised}
            paddingX={1}
            onClick={() => localRef.current?.scrollToBottom()}
          >
            <Text color={colors.primary} bold wrap="truncate-end">
              ↓ {indicator.linesBelow}{tr(' line', ' 行')}{indicator.linesBelow === 1 ? '' : 's'}{tr(' below', ' 在下方')}
            </Text>
            {columns >= 44 ? <Text color={colors.muted} wrap="truncate-end">{tr(' · End to jump', ' · 按 End 跳转')}</Text> : null}
          </Box>
        </Box>
      ) : null}
    </Box>
  );
};
