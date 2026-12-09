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

export interface TranscriptViewportProps {
  children: ReactNode;
  scrollRef?: MutableRefObject<ScrollBoxHandle | null>;
  stickyBottom?: boolean;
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

  useEffect(() => {
    if (!scrollHandle) return;
    syncIndicator();
    return scrollHandle.subscribe(syncIndicator);
  }, [scrollHandle, syncIndicator]);

  useEffect(() => {
    syncIndicator();
  });

  const runScroll = (
    apply: (scroll: ScrollBoxHandle) => void,
    event: { stopImmediatePropagation: () => void },
  ) => {
    const scroll = localRef.current;
    if (!scroll) return;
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
      runScroll((s) => s.scrollTo(0), event);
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
              ↓ {indicator.linesBelow} line{indicator.linesBelow === 1 ? '' : 's'} below
            </Text>
            {columns >= 44 ? <Text color={colors.muted} wrap="truncate-end"> · End to jump</Text> : null}
          </Box>
        </Box>
      ) : null}
    </Box>
  );
};
