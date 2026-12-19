import { useCallback, useLayoutEffect, useRef, type UIEvent } from "react";

/** How close to the bottom (px) still counts as "reading the latest". */
export const FOLLOW_SLACK = 60;

/** Whether a scroll box is at (or within FOLLOW_SLACK of) its bottom. */
export function nearBottom(el: { scrollHeight: number; scrollTop: number; clientHeight: number }) {
  return el.scrollHeight - el.scrollTop - el.clientHeight < FOLLOW_SLACK;
}

/**
 * Keep a scrolling message list on its newest message while the reader is there.
 *
 * The list follows the bottom when `change` changes (a new or longer message), unless
 * the reader has scrolled up; scrolling back down resumes following. It starts at the
 * bottom, so a reopened conversation shows its latest turn, not its first.
 */
export function useFollowBottom<T extends HTMLElement>(change: unknown) {
  const ref = useRef<T | null>(null);
  const follow = useRef(true);
  useLayoutEffect(() => {
    const el = ref.current;
    if (el && follow.current) el.scrollTop = el.scrollHeight;
  }, [change]);
  const onScroll = useCallback((e: UIEvent<T>) => {
    follow.current = nearBottom(e.currentTarget);
  }, []);
  return { ref, onScroll };
}
