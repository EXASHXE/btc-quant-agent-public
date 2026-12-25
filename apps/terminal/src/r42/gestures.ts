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
const DRAG_LOCK_DX = 10;
const DRAG_LOCK_RATIO = 1.25;
const RUBBER_BAND_FACTOR = 0.28;
const MAX_DRAG_PX = 96;
const SPRING_BACK_MS = 200;
const SPRING_BACK_TRANSITION = `transform ${SPRING_BACK_MS}ms cubic-bezier(0.22, 1, 0.36, 1)`;

function prefersReducedMotion(): boolean {
  if (typeof window === 'undefined' || typeof window.matchMedia !== 'function') return false;
  return window.matchMedia('(prefers-reduced-motion: reduce)').matches;
}

function clearStageTransform(stage: HTMLElement | null) {
  if (!stage) return;
  stage.style.transition = '';
  stage.style.transform = '';
}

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
  stageRef,
}: {
  enabled: boolean;
  tabs: readonly T[];
  activeTab: T;
  onChangeTab: (next: T, dir: 'left' | 'right') => void;
  containerRef: RefObject<HTMLElement | null>;
  stageRef?: RefObject<HTMLElement | null>;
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

    let start: { x: number; y: number; t: number; locked: boolean; cancelled: boolean } | null = null;
    let springTimer: number | null = null;

    const clearSpringTimer = () => {
      if (springTimer !== null) {
        window.clearTimeout(springTimer);
        springTimer = null;
      }
    };

    const springBack = (stage: HTMLElement | null) => {
      if (!stage) return;
      if (prefersReducedMotion()) {
        clearStageTransform(stage);
        return;
      }
      stage.style.transition = SPRING_BACK_TRANSITION;
      stage.style.transform = 'translate3d(0, 0, 0)';
      clearSpringTimer();
      springTimer = window.setTimeout(() => {
        springTimer = null;
        clearStageTransform(stage);
      }, SPRING_BACK_MS);
    };

    const onTouchStart = (e: TouchEvent) => {
      clearSpringTimer();
      if (shouldIgnoreTabSwipeStart(e.touches[0]?.clientX ?? 0, window.innerWidth, e.target, e.touches.length, el)) {
        start = null;
        return;
      }
      const touch = e.touches[0];
      start = { x: touch.clientX, y: touch.clientY, t: Date.now(), locked: false, cancelled: false };
    };

    const onTouchMove = (e: TouchEvent) => {
      if (!start || start.cancelled) return;
      const touch = e.touches[0];
      if (!touch) return;
      const dx = touch.clientX - start.x;
      const dy = touch.clientY - start.y;

      if (!start.locked) {
        if (Math.abs(dx) > DRAG_LOCK_DX && Math.abs(dx) > Math.abs(dy) * DRAG_LOCK_RATIO) {
          start.locked = true;
        } else if (Math.abs(dy) > DRAG_LOCK_DX && Math.abs(dy) > Math.abs(dx)) {
          start.cancelled = true;
          return;
        } else {
          return;
        }
      }

      const stage = stageRef?.current ?? null;
      if (!stage || prefersReducedMotion()) return;

      const list = tabsRef.current;
      const idx = list.indexOf(activeRef.current);
      const pastStart = dx > 0 && idx <= 0;
      const pastEnd = dx < 0 && idx >= list.length - 1;
      const damped = pastStart || pastEnd ? dx * RUBBER_BAND_FACTOR : dx;
      const visualDx = Math.max(-MAX_DRAG_PX, Math.min(MAX_DRAG_PX, damped));

      stage.style.transition = 'none';
      stage.style.transform = `translate3d(${visualDx}px, 0, 0)`;
    };

    const onTouchCancel = () => {
      const wasLocked = Boolean(start?.locked);
      start = null;
      const stage = stageRef?.current ?? null;
      if (wasLocked) {
        springBack(stage);
      } else {
        clearStageTransform(stage);
      }
    };

    const onTouchEnd = (e: TouchEvent) => {
      if (!start) return;
      const s = start;
      start = null;
      const stage = stageRef?.current ?? null;
      const touch = e.changedTouches[0];
      if (!touch) {
        if (s.locked) springBack(stage);
        return;
      }
      const dx = touch.clientX - s.x;
      const dy = touch.clientY - s.y;
      const dt = Date.now() - s.t;
      const passes =
        !s.cancelled &&
        Math.abs(dx) >= TAB_SWIPE_MIN_DX &&
        Math.abs(dx) > Math.abs(dy) * SWIPE_RATIO &&
        dt < TAB_SWIPE_MAX_DT;

      if (passes) {
        const list = tabsRef.current;
        const idx = list.indexOf(activeRef.current);
        if (idx !== -1 && dx < 0 && idx < list.length - 1) {
          clearStageTransform(stage);
          changeRef.current(list[idx + 1], 'left');
          return;
        }
        if (idx !== -1 && dx > 0 && idx > 0) {
          clearStageTransform(stage);
          changeRef.current(list[idx - 1], 'right');
          return;
        }
      }

      if (s.locked) {
        springBack(stage);
      } else {
        clearStageTransform(stage);
      }
    };

    el.addEventListener('touchstart', onTouchStart, { passive: true });
    el.addEventListener('touchmove', onTouchMove, { passive: true });
    el.addEventListener('touchend', onTouchEnd, { passive: true });
    el.addEventListener('touchcancel', onTouchCancel, { passive: true });
    return () => {
      clearSpringTimer();
      clearStageTransform(stageRef?.current ?? null);
      el.removeEventListener('touchstart', onTouchStart);
      el.removeEventListener('touchmove', onTouchMove);
      el.removeEventListener('touchend', onTouchEnd);
      el.removeEventListener('touchcancel', onTouchCancel);
    };
  }, [enabled, containerRef, stageRef]);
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
