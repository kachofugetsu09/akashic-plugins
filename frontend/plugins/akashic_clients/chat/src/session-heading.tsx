import { useChatFactories } from "./chat-factories";
import { useEffect, useRef, useState } from "react";

// 标签页标题跟随当前会话，开着几个标签也分得清；页面在后台时本轮答完，标题前加"●"，回到页面即清除。
export function useDocumentTitle(title: string, generating: boolean, assistantName: string): void {
  const unseen = useRef(false);
  const wasGenerating = useRef(generating);
  // 必要 effect：document.title 与页面可见性都在 React 之外。
  useEffect(() => {
    if (wasGenerating.current && !generating && document.hidden) unseen.current = true;
    wasGenerating.current = generating;
    const apply = () => {
      if (!document.hidden) unseen.current = false;
      document.title = `${unseen.current ? "● " : ""}${title ? `${title} · ` : ""}${assistantName}`;
    };
    apply();
    document.addEventListener("visibilitychange", apply);
    return () => document.removeEventListener("visibilitychange", apply);
  }, [title, generating, assistantName]);
}

/** 会话标题：双击进入行内编辑；只编辑会话名，项目前缀是展示拼接、不参与提交。 */
export function SessionHeadingTitle({ heading, value, onRename }: {
  heading: string;
  value: string;
  onRename?: (title: string) => Promise<void>;
}) {
  const { MarqueeText } = useChatFactories();
  const [editing, setEditing] = useState(false);
  const [busy, setBusy] = useState(false);
  const [draft, setDraft] = useState("");
  const inputRef = useRef<HTMLInputElement>(null);
  const cancelledRef = useRef(false);
  // 回车提交后紧接着失焦会再触发一次 commit；请求未回时只认第一次。
  const inFlightRef = useRef(false);
  if (!onRename) return <h1 title={heading}><MarqueeText>{heading}</MarqueeText></h1>;
  const start = () => {
    cancelledRef.current = false;
    setDraft(value);
    setEditing(true);
    window.setTimeout(() => {
      inputRef.current?.focus();
      inputRef.current?.select();
    }, 0);
  };
  const commit = async () => {
    if (cancelledRef.current || inFlightRef.current) return;
    const title = draft.trim();
    if (title === value.trim()) {
      setEditing(false);
      return;
    }
    inFlightRef.current = true;
    setBusy(true);
    try {
      await onRename(title);
      setEditing(false);
    } catch {
      // 错误已由 controller 上报；编辑态保留，用户可再试或按 Esc 放弃。
    } finally {
      inFlightRef.current = false;
      setBusy(false);
    }
  };
  if (!editing) return <h1 title={heading} data-akashic-private="title" onDoubleClick={start}><MarqueeText>{heading}</MarqueeText></h1>;
  return <><input
    ref={inputRef}
    className="conversation-heading-input"
    data-akashic-private="title"
    value={draft}
    maxLength={200}
    aria-label="重命名会话"
    readOnly={busy}
    onChange={(event) => setDraft(event.target.value)}
    onKeyDown={(event) => {
      // 输入法组合中的回车、Esc 属于输入法，不提交也不放弃编辑。
      if (event.nativeEvent.isComposing || event.nativeEvent.keyCode === 229) return;
      if (event.key === "Enter") {
        event.preventDefault();
        void commit();
      } else if (event.key === "Escape") {
        event.preventDefault();
        cancelledRef.current = true;
        setEditing(false);
      }
    }}
    onBlur={() => void commit()}
  />{busy ? <span className="session-write-status" role="status">正在保存…</span> : null}</>;
}
