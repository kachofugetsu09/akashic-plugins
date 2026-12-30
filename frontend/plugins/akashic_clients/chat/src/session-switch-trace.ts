import type { WebOperation } from "@akashic/web-ui-v1";

// 同一会话可以在旧跟随确认到达前再次打开。只有本次订阅和历史都就绪才等下一帧。
export class SessionSwitchTrace {
  requestId?: string;
  private historyReady = false;
  private followReady = false;
  private done = false;

  constructor(readonly sessionId: string, private readonly op: WebOperation) {
    op.mark("click");
  }

  follow(sessionId: string, requestId: string) {
    if (this.done || this.sessionId !== sessionId) return;
    this.requestId = requestId;
    this.followReady = false;
  }

  following(sessionId: string, requestId: string) {
    if (this.done || this.followReady || this.sessionId !== sessionId || this.requestId !== requestId) return;
    this.followReady = true;
    this.op.mark("ws_following");
    this.finish();
  }

  history() {
    if (this.done || this.historyReady) return;
    this.historyReady = true;
    this.op.mark("history_ready");
    this.finish();
  }

  end(outcome: string) {
    if (this.done) return;
    this.done = true;
    this.op.end(outcome);
  }

  private finish() {
    if (!this.historyReady || !this.followReady) return;
    const requestId = this.requestId;
    requestAnimationFrame(() => {
      if (this.done || this.requestId !== requestId) return;
      this.op.mark("next_frame_est");
      this.end("ok");
    });
  }
}
