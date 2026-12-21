import { useEffect, useRef, type RefObject } from 'react';

const TAB_SWIPE_IGNORE_SELECTOR = [
  'canvas',
  '.r42-lwc-host',
  '.r42-lwc-wrap',
  '.r42-table-wrap',
  '.r42-periods',
  '.r42-ai-prompts',
  '.r42-underline-tabs',
  'input',
  'select',
  'textarea',
  '[data-swipe-ignore="true"]',
].join(',');

const BACK_SWIPE_IGNORE_SELECTOR = [
  'canvas',
  '.r42-lwc-host',
  '.r42-lwc-wrap',
  '.r42-table-wrap',
  'input',
  'select',
  'textarea',
  '[data-swipe-ignore="true"]',
].join(',');

const EDGE_GUARD_PX = 24;
const TAB_SWIPE_MIN_DX = 56;
const BACK_SWIPE_MIN_DX = 68;
const SWIPE_RATIO = 1.6;
const TAB_SWIPE_MAX_DT = 650;

function hasHorizontalScrollerAncestor(target: EventTarget | null, stopAt: Element | null): boolean {
  let node = target instanceof Element ? target : null;
  while (node && node !== stopAt) {
    if (node instanceof HTMLElement && node.scrollWidth > node.clientWidth + 2) {
      const ox = window.getComputedStyle(node).overflowX;
      if (ox === 'auto' || ox === 'scroll') return true;
    }
    node = node.parentElement;
  }
  return false;
}

export function shouldIgnoreTabSwipeStart(
  startX: number,
  windowWidth: number,
  target: EventTarget | null,
  touchCount: number,
  stopAt: Element | null = null
): boolean {
  if (touchCount !== 1) return true;
  if (startX < EDGE_GUARD_PX || startX > windowWidth - EDGE_GUARD_PX) return true;
  if (target instanceof Element && target.closest(TAB_SWIPE_IGNORE_SELECTOR)) return true;
  if (hasHorizontalScrollerAncestor(target, stopAt)) return true;
  return false;
}

export function shouldIgnoreBackSwipeStart(
  target: EventTarget | null,
  touchCount: number,
  stopAt: Element | null = null
): boolean {
  if (touchCount !== 1) return true;
  if (target instanceof Element && target.closest(BACK_SWIPE_IGNORE_SELECTOR)) return true;
  if (hasHorizontalScrollerAncestor(target, stopAt)) return true;
  return false;
}

export function useHorizontalTabSwipe<T extends string>({
  enabled,
  tabs,
  activeTab,
  onChangeTab,
  containerRef,
}: {
  enabled: boolean;
  tabs: readonly T[];
  activeTab: T;
  onChangeTab: (next: T, dir: 'left' | 'right') => void;
  containerRef: RefObject<HTMLElement | null>;
}) {
  const activeRef = useRef(activeTab);
  activeRef.current = activeTab;
  const changeRef = useRef(onChangeTab);
  changeRef.current = onChangeTab;
  const tabsRef = useRef(tabs);
  tabsRef.current = tabs;

  useEffect(() => {
    const el = containerRef.current;
    if (!enabled || !el) return undefined;

    let start: { x: number; y: number; t: number } | null = null;

    const onTouchStart = (e: TouchEvent) => {
      if (shouldIgnoreTabSwipeStart(e.touches[0]?.clientX ?? 0, window.innerWidth, e.target, e.touches.length, el)) {
        start = null;
        return;
      }
      const touch = e.touches[0];
      start = { x: touch.clientX, y: touch.clientY, t: Date.now() };
    };

    const onTouchCancel = () => {
      start = null;
    };

    const onTouchEnd = (e: TouchEvent) => {
      if (!start) return;
      const s = start;
      start = null;
      const touch = e.changedTouches[0];
      if (!touch) return;
      const dx = touch.clientX - s.x;
      const dy = touch.clientY - s.y;
      const dt = Date.now() - s.t;
      if (Math.abs(dx) < TAB_SWIPE_MIN_DX || Math.abs(dx) <= Math.abs(dy) * SWIPE_RATIO || dt >= TAB_SWIPE_MAX_DT) {
        return;
      }
      const list = tabsRef.current;
      const idx = list.indexOf(activeRef.current);
      if (idx === -1) return;
      if (dx < 0 && idx < list.length - 1) {
        changeRef.current(list[idx + 1], 'left');
      } else if (dx > 0 && idx > 0) {
        changeRef.current(list[idx - 1], 'right');
      }
    };

    el.addEventListener('touchstart', onTouchStart, { passive: true });
    el.addEventListener('touchend', onTouchEnd, { passive: true });
    el.addEventListener('touchcancel', onTouchCancel, { passive: true });
    return () => {
      el.removeEventListener('touchstart', onTouchStart);
      el.removeEventListener('touchend', onTouchEnd);
      el.removeEventListener('touchcancel', onTouchCancel);
    };
  }, [enabled, containerRef]);
}

export function useSwipeRightBack({
  enabled,
  onBack,
  containerRef,
}: {
  enabled: boolean;
  onBack: () => void;
  containerRef: RefObject<HTMLElement | null>;
}) {
  const onBackRef = useRef(onBack);
  onBackRef.current = onBack;

  useEffect(() => {
    const el = containerRef.current;
    if (!enabled || !el) return undefined;

    let start: { x: number; y: number } | null = null;

    const onTouchStart = (e: TouchEvent) => {
      if (shouldIgnoreBackSwipeStart(e.target, e.touches.length, el)) {
        start = null;
        return;
      }
      const touch = e.touches[0];
      start = { x: touch.clientX, y: touch.clientY };
    };

    const onTouchCancel = () => {
      start = null;
    };

    const onTouchEnd = (e: TouchEvent) => {
      if (!start) return;
      const s = start;
      start = null;
      const touch = e.changedTouches[0];
      if (!touch) return;
      const dx = touch.clientX - s.x;
      const dy = touch.clientY - s.y;
      if (dx >= BACK_SWIPE_MIN_DX && Math.abs(dx) > Math.abs(dy) * SWIPE_RATIO) {
        onBackRef.current();
      }
    };

    el.addEventListener('touchstart', onTouchStart, { passive: true });
    el.addEventListener('touchend', onTouchEnd, { passive: true });
    el.addEventListener('touchcancel', onTouchCancel, { passive: true });
    return () => {
      el.removeEventListener('touchstart', onTouchStart);
      el.removeEventListener('touchend', onTouchEnd);
      el.removeEventListener('touchcancel', onTouchCancel);
    };
  }, [enabled, containerRef]);
}
