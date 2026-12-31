import { afterLayout } from "./after-layout";

interface ScrollPosition {
  top: number;
  gap: number;
}
type Reader = (position: ScrollPosition) => void | (() => void);
const readers = new WeakMap<HTMLElement, Set<Reader>>();

/** Scroll events can arrive between a Markdown commit and layout. Sample once after
 * layout and apply header/anchor writes only after every reader has measured. */
export function observeReadingScroll(scroller: HTMLElement, read: Reader): () => void {
  let group = readers.get(scroller);
  if (!group) {
    group = new Set();
    readers.set(scroller, group);
    let cancel: (() => void) | undefined;
    const schedule = () => {
      cancel ??= afterLayout(scroller, () => {
        cancel = undefined;
        const top = scroller.scrollTop;
        const gap = scroller.scrollHeight - scroller.clientHeight - top;
        const writes = Array.from(group!, (reader) => reader({ top, gap }));
        for (const write of writes) write?.();
      });
    };
    scroller.addEventListener("scroll", schedule, { passive: true });
    const cleanup = () => {
      cancel?.();
      scroller.removeEventListener("scroll", schedule);
      readers.delete(scroller);
    };
    disposers.set(scroller, cleanup);
  }
  group.add(read);
  return () => {
    group.delete(read);
    if (!group.size) disposers.get(scroller)?.();
  };
}

const disposers = new WeakMap<HTMLElement, () => void>();
