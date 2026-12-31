import type { WebOperation } from "@akashic/web-ui-v1";

/** A visible message and an acknowledged subscription are independent milestones.
 * IntersectionObserver is a post-layout visibility estimate, not a paint timestamp. */
export class SessionSwitchTrace {
  requestId?: string;
  private historyReady = false;
  private shown = false;
  private synced = false;
  private observer?: IntersectionObserver;
  private readonly visibility = () => { if (document.hidden) this.end("background"); };

  constructor(readonly sessionId: string, private readonly view: WebOperation, private readonly sync: WebOperation) {
    view.mark("click");
    document.addEventListener("visibilitychange", this.visibility);
    this.visibility();
  }

  follow(sessionId: string, requestId: string) {
    if (this.synced || this.sessionId !== sessionId) return;
    this.requestId = requestId;
    this.sync.mark("ws_send");
  }

  following(sessionId: string, requestId: string) {
    if (this.synced || this.sessionId !== sessionId || this.requestId !== requestId) return;
    this.synced = true;
    this.sync.mark("ws_following");
    this.sync.end("ok");
    this.cleanup();
  }

  history() {
    if (this.historyReady || this.shown) return;
    this.historyReady = true;
    this.view.mark("history_ready");
  }

  get needsBody() { return !this.shown && !this.observer && this.historyReady; }

  committed(sessionId: string, elements: Iterable<HTMLElement>, empty: boolean) {
    if (this.shown || this.sessionId !== sessionId || !this.historyReady) return;
    if (empty) {
      this.finishView("empty");
      return;
    }
    if (this.observer) return;
    this.view.mark("body_commit");
    this.observer = new IntersectionObserver(entries => {
      if (this.shown || document.hidden || !entries.some(entry => entry.isIntersecting
        && entry.target.isConnected && entry.intersectionRect.height > 0 && entry.intersectionRect.width > 0)) return;
      this.view.mark("body_visible_est");
      this.finishView("ok");
    });
    for (const row of elements) this.observer.observe(row);
  }

  end(outcome: string) {
    if (!this.synced) this.sync.end(outcome);
    this.synced = true;
    this.finishView(outcome);
  }

  private finishView(outcome: string) {
    if (!this.shown) this.view.end(outcome);
    this.shown = true;
    this.observer?.disconnect();
    this.cleanup();
  }

  private cleanup() {
    if (this.shown && this.synced) document.removeEventListener("visibilitychange", this.visibility);
  }
}
