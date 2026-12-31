import { afterLayout } from "./after-layout";

interface ScrollPosition {
  top: number;
  gap: number;
}
type Reader = (position: ScrollPosition) => void | (() => void);
const groups = new WeakMap<HTMLElement, ReturnType<typeof readingGroup>>();

function readingGroup(scroller: HTMLElement) {
  const readers = new Set<Reader>();
  let cancel: (() => void) | undefined;
  const schedule = () => {
    cancel ??= afterLayout(scroller, () => {
      cancel = undefined;
      const top = scroller.scrollTop;
      const gap = scroller.scrollHeight - scroller.clientHeight - top;
      const writes = Array.from(readers, (reader) => reader({ top, gap }));
      for (const write of writes) write?.();
    });
  };
  scroller.addEventListener("scroll", schedule, { passive: true });
  return { readers, schedule, dispose() {
    cancel?.();
    scroller.removeEventListener("scroll", schedule);
    groups.delete(scroller);
  } };
}

/** Scroll events can arrive between a Markdown commit and layout. Sample once after
 * layout and apply header/anchor writes only after every reader has measured. */
export function observeReadingScroll(scroller: HTMLElement, read: Reader): () => void {
  const group = groups.get(scroller) ?? readingGroup(scroller);
  groups.set(scroller, group);
  group.readers.add(read);
  return () => {
    if (group.readers.delete(read) && !group.readers.size) group.dispose();
  };
}

export function requestReadingSample(scroller: HTMLElement) {
  groups.get(scroller)?.schedule();
}

// A late resize after prepend must not undo a new navigation or reader gesture.
const pins = new WeakMap<HTMLElement, AbortController>();

export function releaseHistoryPin(scroller: HTMLElement) {
  pins.get(scroller)?.abort();
}

export function watchHistoryPin(scroller: HTMLElement, resize: ResizeObserver) {
  releaseHistoryPin(scroller);
  const pin = new AbortController();
  pins.set(scroller, pin);
  const stop = () => pin.abort();
  pin.signal.addEventListener("abort", () => {
    pins.delete(scroller);
    resize.disconnect();
  }, { once: true });
  for (const type of ["wheel", "touchmove", "keydown", "pointerdown"]) {
    scroller.addEventListener(type, stop, { signal: pin.signal, capture: true, passive: true });
  }
  return stop;
}
