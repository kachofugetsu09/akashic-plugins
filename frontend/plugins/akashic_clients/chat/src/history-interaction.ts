import { observeReadingScroll, requestReadingSample } from "./reading-scroll";

/** Track input before the response arrives. A boundary owns at most one waiting
 * response. A real scrollend releases it immediately, including nested scrolls. */
export function historyInteraction(root: HTMLElement, older: boolean) {
  const listeners = new AbortController();
  const options = { passive: true, capture: true, signal: listeners.signal };
  let touching = false;
  let moving: EventTarget | null = null;
  let quiet = 0;
  let release: (() => void) | undefined;
  const stop = () => {
    window.clearTimeout(quiet);
    moving = null;
    if (!touching) release?.();
  };
  const motion = (event: Event) => {
    moving = event.target;
    window.clearTimeout(quiet);
    // Wheel at a limit, interrupted gestures and browsers without scrollend.
    quiet = window.setTimeout(stop, 140);
  };
  root.addEventListener("touchstart", () => { touching = true; }, options);
  const lift = (event: TouchEvent) => {
    touching = event.touches.length > 0;
    if (!moving && !touching) release?.();
  };
  root.addEventListener("touchend", lift, options);
  root.addEventListener("touchcancel", lift, options);
  root.addEventListener("wheel", motion, options);
  root.addEventListener("scroll", motion, options);
  root.addEventListener("scrollend", (event) => {
    if (moving === event.target) stop();
  }, options);

  function wait(signal: AbortSignal) {
    if (signal.aborted || (!touching && !moving)) return;
    return new Promise<void>((resolve) => {
      const done = () => {
        unsubscribe();
        signal.removeEventListener("abort", done);
        release = undefined;
        resolve();
      };
      // Check once even for a stationary finger. Keep following the edge if
      // the user continues scrolling while the completed request is parked.
      const close = (distance: number) => distance <= 160;
      const unsubscribe = observeReadingScroll(root, ({ top, gap }) => close(older ? top : gap) ? done : undefined);
      requestReadingSample(root);
      signal.addEventListener("abort", done, { once: true });
      release = done;
    });
  }

  return { wait, dispose() {
    listeners.abort();
    window.clearTimeout(quiet);
    release?.();
  } };
}
