import type { WebModulePayload } from "./webBootstrap";

export type Sample = { kind: string; at: number; duration?: number; [key: string]: unknown };
export type Owner = { pluginId: string; slot?: string; entryId?: string };

const INTERACTIVE = "[data-perf], button, a[href], summary, input, textarea, select, label, [role=button], [role=tab], [role=menuitem], [role=option], [role=switch], [role=checkbox], [tabindex]";

// Tailwind 工具类不表达「点的是什么」，取动作名时跳过。
const UTILITY = /^(w|h|size|min|max|p[xytrbl]?|m[xytrbl]?|text|bg|border|rounded|flex|grid|gap|items|justify|font|leading|tracking|overflow|shadow|ring|outline|opacity|z|top|left|right|bottom|inset|col|row|self|place|space|divide|cursor|select|resize|transition|duration|ease|animate|sr|truncate|shrink|grow|basis|order|align|whitespace|break|fill|stroke|field-sizing)(-|$)/;

interface EventTiming extends PerformanceEntry {
  readonly interactionId?: number;
  readonly processingStart: number;
  readonly processingEnd: number;
  readonly target: Node | null;
}

interface ScriptTiming {
  startTime: number;
  forcedStyleAndLayoutDuration: number;
  sourceCharPosition: number;
  readonly duration: number;
  readonly invoker: string;
  readonly sourceURL: string;
  readonly sourceFunctionName: string;
}

interface AnimationFrameTiming extends PerformanceEntry {
  readonly blockingDuration: number;
  readonly renderStart: number;
  readonly styleAndLayoutStart: number;
  readonly scripts: readonly ScriptTiming[];
}

const round = (value: number): number => Math.round(value * 10) / 10;

// 动作名：优先显式的 data-perf，其次最近可交互元素的语义 class（跳过 Tailwind 变体与状态类），不读取可能含用户内容的标签文本。
function describe(node: Node | null): string {
  const element = node instanceof Element ? node : node?.parentElement ?? null;
  if (!element) return "";
  // boundary-ok: data-perf 是前端打点的公开约定，由本模块定义，任何单元都可以给动作标名
  const labelled = element.closest<HTMLElement>("[data-perf]");
  if (labelled?.dataset.perf) return labelled.dataset.perf.slice(0, 120);
  const owner = element.closest(INTERACTIVE) ?? element;
  const tokens = [...owner.classList].filter((token) => /^[a-z][\w-]*$/i.test(token) && !UTILITY.test(token) && !/^(is|has)-|^(open|active|selected|disabled)$/.test(token));
  const named = tokens.find((token) => /[-_]/.test(token)) ?? tokens[0];
  if (named) return `${owner.tagName.toLowerCase()}.${named}`.slice(0, 120);
  return owner.tagName.toLowerCase();
}

function shortSource(url: string): string {
  try {
    if (!url) return "unknown";
    const parts = new URL(url, location.href).pathname.split("/").filter(Boolean);
    return parts.slice(-2).join("/");
  } catch {
    return "";
  }
}

type Asset = { plugin_id: string; moduleSha256: string };
const assets = new Map<string, Asset>();
function assetFor(source: string) {
  const known = assets.get(source);
  if (known || !source.startsWith(location.origin + "/")) return known;
  const url = new URL(source);
  const plugin_id = url.searchParams.get("plugin_id");
  const moduleSha256 = url.searchParams.get("sha256");
  if (plugin_id && moduleSha256) return { plugin_id, moduleSha256 };
  const bundle = url.pathname.match(/^\/dashboard\/modules\/([^/]+)\//);
  return bundle ? assets.get(location.origin + bundle[0] + "web_module.js") : undefined;
}
export function registerAsset(url: string, { pluginId, moduleSha256 }: WebModulePayload) {
  assets.set(new URL(url, location.href).href, { plugin_id: pluginId, moduleSha256 });
  if (assets.size > 1024) assets.delete(assets.keys().next().value!);
}

interface Frame {
  id: string;
  timing: AnimationFrameTiming;
  matched: boolean;
}
interface Paint extends PerformanceEntry {
  interactionId: number;
  largestContentfulPaint?: { element?: Element };
}

const wall = (t: number) => Date.now() - Math.round(performance.now() - t);

// LoAF 的 blocking 和强排只有总量，按交集占比分摊。render 包含 style_layout，不能相加。
function attribute(frames: Frame[], start: number, end: number) {
  const overlap = (a: number, b: number) => Math.max(0, Math.min(end, b) - Math.max(start, a));
  let script = 0, forced = 0, layout = 0, render = 0, blocking = 0, longest = 0;
  let heavy: ScriptTiming | undefined;
  const frame_ids: string[] = [];
  for (const frame of frames) {
    const f = frame.timing, finish = f.startTime + f.duration;
    const span = overlap(f.startTime, finish);
    if (!span) continue;
    frame_ids.push(frame.id);
    blocking += f.blockingDuration * span / f.duration;
    if (f.renderStart) render += overlap(f.renderStart, finish);
    if (f.styleAndLayoutStart) layout += overlap(f.styleAndLayoutStart, finish);
    for (const part of f.scripts) {
      const ms = overlap(part.startTime, part.startTime + part.duration);
      if (!ms) continue;
      script += ms;
      forced += (part.forcedStyleAndLayoutDuration || 0) * ms / part.duration;
      if (ms > longest) { longest = ms; heavy = part; }
    }
  }
  if (!frame_ids.length) return {};
  const asset = heavy && assetFor(heavy.sourceURL);
  return {
    frame_ids, script: round(Math.min(script, end - start)), forced_style_layout: round(forced),
    style_layout: round(layout), render: round(render), blocking: round(blocking),
    script_source: heavy && `${heavy.invoker} @ ${asset?.plugin_id ?? shortSource(heavy.sourceURL)}:${heavy.sourceFunctionName}`.slice(0, 240),
    sourceCharPosition: heavy?.sourceCharPosition, script_plugin_id: asset?.plugin_id, moduleSha256: asset?.moduleSha256,
  };
}

export interface Input {
  time: number;
  text?: boolean;
  action: string;
  plugin_id?: string;
  slot?: string;
  op_id?: string;
}

const typingEvent = /^(keydown|keyup|beforeinput|input|compositionend)$/;
function textControl(node: Node | null) {
  return node instanceof Element && (node.matches("textarea,[contenteditable=true]")
    || (node instanceof HTMLInputElement && !/^(checkbox|radio|button|submit|range|file|color)$/.test(node.type)));
}

export function watchPerformance(ownerMap: WeakMap<Element, Owner>, inputs: Input[], record: (item: Sample) => void) {
  for (const type of ["pointerdown", "pointerup", "click", "keydown", "keyup", "beforeinput", "input", "compositionend"]) {
    window.addEventListener(type, (event) => {
      const path = event.composedPath();
      let owner;
      for (const node of path) {
        if (!(node instanceof HTMLElement)) continue;
        // boundary-ok: data-perf-plugin 和 data-perf-slot 由嵌套插件挂载点声明。
        owner = node.dataset.perfPlugin ? { pluginId: node.dataset.perfPlugin, slot: node.dataset.perfSlot } : ownerMap.get(node);
        if (owner) break;
      }
      const target = path[0] as Node;
      inputs.push({ time: event.timeStamp, text: textControl(target), action: describe(target), plugin_id: owner?.pluginId, slot: owner?.slot });
      if (inputs.length > 48) inputs.shift();
    }, { capture: true, passive: true });
  }

  const pending = new Map<number, { entry: EventTiming; input?: typeof inputs[number]; action: string; typing: boolean }>();
  const frames = new Map<string, Frame>();
  const paints = new Map<number, Paint>();
  // 异步更新可能晚于交互结算。仍在队列时补原记录，已发则按 interaction_id 补一条。
  const settled = new Map<number, { input?: Input; action: string; folded: boolean }>();
  const drains: (() => void)[] = [];
  let timer = 0;
  function settle(force = false) {
    window.clearTimeout(timer);
    timer = 0;
    const before = force ? Infinity : performance.now() - 300;
    for (const [id, item] of pending) {
      const { entry: e, input, action, typing } = item;
      const start = e.startTime, end = start + e.duration;
      if (end > before) continue;
      pending.delete(id);
      const paint = paints.get(id);
      paints.delete(id);
      const base = { at: wall(start), action, plugin_id: input?.plugin_id, slot: input?.slot, duration: e.duration };
      const parts = attribute([...frames.values()], start, end);
      const hits = parts.frame_ids?.map((key) => frames.get(key)!) ?? [];
      const folded = typing && e.duration < 80 && (parts.forced_style_layout ?? 0) < 30 && (paint?.duration ?? 0) < 250
        && !hits.some(({ timing }) => timing.duration >= 150
          || timing.scripts.reduce((sum, part) => sum + (part.forcedStyleAndLayoutDuration || 0), 0) >= 30);
      settled.set(id, { input, action, folded });
      if (settled.size > 128) settled.delete(settled.keys().next().value!);
      if (folded) {
        record({ ...base, kind: "input_hist" });
        continue;
      }
      for (const frame of hits) frame.matched = true;
      const ps = Math.min(e.processingStart, end), pe = Math.min(e.processingEnd, end);
      record({
        ...base, kind: "interaction", interaction_id: id, op_id: input?.op_id,
        event_name: e.name, input_delay: round(Math.max(0, ps - start)), processing: round(Math.max(0, pe - ps)),
        presentation: round(Math.max(0, end - pe)),
        ...parts, max_frame_ms: hits.length ? round(Math.max(...hits.map((f) => f.timing.duration))) : undefined, plugin_id: input?.plugin_id ?? parts.script_plugin_id,
        icp_ms: paint && round(paint.duration), icp_target: paint && describe(paint.largestContentfulPaint?.element ?? null),
        dom: document.getElementsByTagName("*").length, width: innerWidth, touch: matchMedia("(pointer: coarse)").matches,
      });
    }
    for (const [id, frame] of frames) {
      const f = frame.timing, end = f.startTime + f.duration;
      if (end > before || [...pending.values()].some(({ entry: e }) =>
        e.startTime < end && e.startTime + e.duration > f.startTime)) continue;
      frames.delete(id);
      if (frame.matched) continue;
      const parts = attribute([frame], f.startTime, end);
      if (f.duration >= 150 || Number(parts.forced_style_layout) >= 30) {
        record({ kind: "loaf", at: wall(f.startTime), duration: round(f.duration), frame_id: id, ...parts, plugin_id: parts.script_plugin_id });
      }
    }
    if (!force && (pending.size || frames.size)) schedule();
  }
  function schedule() {
    if (!timer) timer = window.setTimeout(settle, 320);
  }
  function observe<T extends PerformanceEntry>(type: string, consume: (entry: T) => void) {
    if (!globalThis.PerformanceObserver?.supportedEntryTypes?.includes(type)) return;
    const read = (list: PerformanceEntry[]) => {
      for (const entry of list) consume(entry as T);
      if (list.length) schedule();
    };
    const observer = new PerformanceObserver((list) => read(list.getEntries()));
    observer.observe({ type, buffered: true, durationThreshold: 16 } as PerformanceObserverInit);
    drains.push(() => read(observer.takeRecords()));
  }
  // 冻结前开始的帧可能直到切回才投递。跨隐藏区间的整帧总量无法拆成前台耗时，
  // 也不能把它按时长分摊给切回后的交互。隐藏时仍允许 drain 已完成的前台帧。
  let visibleFrom = document.hidden ? Infinity : 0;
  let visibleUntil = Infinity;
  document.addEventListener("visibilitychange", () => {
    if (document.hidden) visibleUntil = performance.now();
    else {
      visibleFrom = performance.now();
      visibleUntil = Infinity;
    }
  });
  observe<AnimationFrameTiming>("long-animation-frame", (timing) => {
    if (timing.startTime < visibleFrom || timing.startTime + timing.duration > visibleUntil) return;
    const id = String(timing.startTime);
    if (!frames.has(id)) frames.set(id, { id, timing, matched: false });
    if (frames.size > 128) frames.delete(frames.keys().next().value!);
  });
  observe<EventTiming>("event", (e) => {
    const id = e.interactionId;
    if (!id) return;
    const known = pending.get(id);
    const input = [...inputs].reverse().find((i) => Math.abs(i.time - e.startTime) < 2);
    if (known && known.entry.duration >= e.duration) {
      if (!known.input?.op_id && input?.op_id) known.input = input;
      return;
    }
    const action = input?.action || describe(e.target) || known?.action || e.name;
    const typing = typingEvent.test(e.name) && (e.target ? textControl(e.target) : input?.text === true);
    const origin = known?.input?.op_id ? known.input : input ?? known?.input;
    pending.set(id, { entry: e, input: origin, action, typing });
  });
  observe<Paint>("interaction-contentful-paint", (paint) => {
    const id = paint.interactionId;
    const item = settled.get(id);
    if (item) {
      if (item.folded && paint.duration < 250) return;
      const { input, action } = item;
      record({ kind: "icp", at: wall(paint.startTime), action, plugin_id: input?.plugin_id, op_id: input?.op_id,
        interaction_id: id, icp_ms: round(paint.duration), icp_target: describe(paint.largestContentfulPaint?.element ?? null) });
      return;
    }
    paints.set(id, paint);
    if (paints.size > 128) paints.delete(paints.keys().next().value!);
  });
  return () => {
    for (const drain of drains) drain();
    settle(true);
  };
}
