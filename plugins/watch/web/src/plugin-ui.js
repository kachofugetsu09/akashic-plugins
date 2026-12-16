import "./plugin-ui.css";

// 值班面板：只认识“来源”“事件”“回合”，不认识任何一种具体的来源；多一个来源就多一行，画法都一样。
const ICON = '<svg viewBox="0 0 16 16" fill="none" stroke="currentColor" stroke-width="1.5" stroke-linecap="round"><circle cx="8" cy="8" r="5.5"/><path d="M8 5v3l2 1.5"/></svg>';
const STATUS = { "进行中": "进行中…", complete: "做完了", timeout: "超时", failed: "失败", error: "出错", cancelled: "被取消" };
const status = (round) => STATUS[round.status] ?? round.status;
const TABS = [["today", "这一天"], ["ledger", "账本"], ["WATCH.md", "嘱托"], ["notes.md", "便签"], ["inbox.md", "待看"]];
const OPAQUE_MARK = "正文只有占位，实际内容在别处";
const RETURNED_MARK = "〔上一轮没看到内容就划掉了，已放回〕";

function h(tag, className, text, children) {
  const node = document.createElement(tag);
  if (className) node.className = className;
  if (text != null) node.textContent = text;
  for (const child of children ?? []) if (child) node.append(child);
  return node;
}
const fmt = (value) => value >= 1e9 ? `${(value / 1e9).toFixed(2)}B` : value >= 1e6 ? `${(value / 1e6).toFixed(1)}M`
  : value >= 1e4 ? `${Math.round(value / 1e3)}k` : value >= 1e3 ? `${(value / 1e3).toFixed(1)}k` : String(value);
const hitRate = (item) => item.cache_reported_calls && item.hit_input_tokens
  ? `${Math.round(item.hit_tokens / item.hit_input_tokens * 100)}%` : "—";
const usageText = (item) => item.reported_calls
  ? `${item.calls} 次 · 输入 ${fmt(item.input_tokens)} · 命中 ${hitRate(item)} · 输出 ${fmt(item.output_tokens)}`
  : `${item.calls} 次 · 用量未知`;
const briefUsage = (label, total) => !total?.calls ? `${label} 无`
  : total.reported_calls ? `${label} ${fmt(total.input_tokens)}（命中 ${hitRate(total)}）`
  : `${label} ${total.calls} 次`;
const allRounds = (data) => data.ticks.flatMap((tick) => tick.rounds.map((round) => ({ ...round, at: tick.at, tick })));
const allVerdicts = (data) => data.ticks.flatMap((tick) => tick.verdicts.map((item) => ({ ...item, at: tick.at })));
const verdictCount = (item) => (item.to === "log_summary" ? Number(item.count || 0) : 1);
const totalVerdicts = (data) => allVerdicts(data).reduce((sum, item) => sum + verdictCount(item), 0);
const totalQuiet = (data) => allVerdicts(data).reduce((sum, item) => sum + (item.to === "log_summary" ? Number(item.count || 0) : item.to === "log" ? 1 : 0), 0);

function usageList(models) {
  if (!models?.length) return null;
  return h("ul", "watch-usage-list", null, models.map((item) =>
    h("li", null, null, [h("span", "watch-model", item.model), h("span", "watch-stat", usageText(item))])));
}

function summary(data) {
  const said = data.talk.filter((row) => row.kind === "push").length;
  return `看了 ${totalVerdicts(data)} 件事，叫醒主 Agent ${allRounds(data).length} 次，对你说了 ${said} 句`;
}

// 面板顶上的一句话：到你面前的有几句，它动过几处，外面的事有多少只记了一笔。
function lede(data) {
  const said = data.talk.filter((row) => row.kind === "push").length;
  const did = allRounds(data).reduce((total, round) => total + round.left.filter((item) => item.kind !== "said").length, 0);
  return `它对你说了 ${said} 句话，自己动了 ${did} 处。外面来了 ${totalVerdicts(data)} 件事，${totalQuiet(data)} 件只记了一笔。`;
}

function button(className, text, onClick, label) {
  const node = h("button", className, text);
  node.type = "button";
  if (label) node.setAttribute("aria-label", label);
  node.addEventListener("click", onClick);
  return node;
}

function section(title, hint, children) {
  return h("section", "watch-sec", null, [h("h3", null, title, [hint ? h("small", null, hint) : null]), ...children]);
}

function ledgerPulse(data) {
  const c = data.ledger?.counts ?? {};
  const inboxLen = parseInbox(data.files?.["inbox.md"]).length;
  const parts = [
    c.guess ? `在猜 ${c.guess}` : "",
    c.try ? `在试 ${c.try}` : "",
    c.check ? `在查 ${c.check}` : "",
    c.change ? `待验 ${c.change}` : "",
    c.waiting ? `等回音 ${c.waiting}` : "",
    c.unseen ? `未看清 ${c.unseen}` : "",
    inboxLen ? `待看 ${inboxLen}` : "",
  ].filter(Boolean);
  return parts.length ? h("p", `watch-sub${c.unseen ? " watch-soon" : ""}`, `账本：${parts.join(" · ")}`) : null;
}

function compactView(data, panel) {
  const rounds = allRounds(data).map((round) => ({ at: round.at, text: `${round.label}：${round.question_note || round.said || status(round)}` }));
  const said = data.talk.filter((row) => row.kind === "push").map((row) => ({ at: row.at, text: `说了一句：${row.text}` }));
  const recent = [...rounds, ...said].sort((a, b) => b.at.localeCompare(a.at)).slice(0, 4);
  const hasUsage = data.usage?.watcher?.total?.calls || data.usage?.agent?.total?.calls;
  return h("div", "watch-compact", null, [
    h("p", "watch-line", `今天${summary(data)}`),
    h("p", "watch-sub", `每 ${data.interval} 分钟看一次 · 上次 ${data.ticks.at(-1)?.at ?? "还没有"}`),
    hasUsage ? h("p", "watch-sub watch-stat", `${briefUsage("值班", data.usage.watcher.total)} · ${briefUsage("唤醒", data.usage.agent.total)}`) : null,
    ledgerPulse(data),
    recent.length ? h("ul", "watch-mini", null, recent.map((row) => h("li", null, null, [h("time", null, row.at), h("span", null, row.text)]))) : null,
    button("watch-more", "看全部", () => panel.setSize("expanded")),
  ]);
}

// 一个回合展开后的内容：它收尾时的交代、改了记忆的哪几行、当时各来源报的状态、一步一步做了什么。
function roundBody(data, round, query) {
  const steps = h("ol", "watch-steps", null, [h("li", "watch-why", "正在读取…")]);
  query("round", { session: round.session }, { cache: round.status === "进行中" ? "none" : "memory" }).then((result) => {
    steps.replaceChildren(...result.steps.map((step) => step.kind === "text"
      ? h("li", "watch-said", step.text)
      : h("li", null, null, [h("code", null, step.tool), document.createTextNode(step.text), step.result ? h("small", null, step.result) : null])));
    if (!result.steps.length) steps.replaceChildren(h("li", "watch-why", "这一轮没有留下记录"));
  }).catch((error) => steps.replaceChildren(h("li", "watch-why", `读取失败：${error instanceof Error ? error.message : error}`)));
  const memory = round.tick.memory.map((item) => h("li", null, null, [h("span", "watch-key", item.mark === "+" ? "新增" : "删去"), h("span", null, item.text)]));
  const env = data.lanes.map((item) => {
    const segment = [...item.segments].reverse().find((row) => row.at <= round.at);
    return segment ? h("li", null, null, [h("span", "watch-key", item.source), h("span", null, segment.text)]) : null;
  }).filter(Boolean);
  const fold = (title, body) => h("details", "watch-fold", null, [h("summary", null, title), body]);
  return h("div", "watch-round-body", null, [
    round.said ? h("p", "watch-said", round.said) : h("p", "watch-why", "它这一轮没有留下交代"),
    memory.length ? h("div", null, null, [h("h4", null, "它改了记忆"), h("ul", "watch-env", null, memory)]) : null,
    env.length ? fold(`当时各来源报告的状态（${env.length}）`, h("ul", "watch-env", null, env)) : null,
    fold(round.steps ? `一步一步做了什么（${round.steps} 步）` : "一步一步做了什么", steps),
    usageList(round.usage?.models),
  ]);
}

// 行内只认两种记号：`代码` 和 **强调**；其余按原文显示。
function rich(text) {
  return String(text).split(/(`[^`]+`)/).filter(Boolean).map((part) => part.startsWith("`") && part.length > 2
    ? h("code", null, part.slice(1, -1)) : document.createTextNode(part.replaceAll("**", "")));
}
const LEFT = { rule: "改了嘱托", note: "记了便签", memory: "改了记忆", file: "改了文件" };

// 一个后台回合一行：它对你说的话直接摆出来，改过的东西逐条列出；点开是当时的状态和每一步。
function questionVerdictClass(verdict) {
  if (verdict === "押中" || verdict === "接成来源" || verdict === "留下") return "said";
  if (verdict === "押错" || verdict === "改回") return "wake";
  return "did";
}

function roundRow(data, round, query) {
  const said = round.left.filter((item) => item.kind === "said");
  const did = round.left.filter((item) => item.kind !== "said");
  const qNote = round.question_note || "";
  const [qOutcome, qTarget] = qNote.split("｜");
  let to = said.length ? ["对你说", "said"] : did.length ? ["悄悄做了", "did"]
    : qNote ? [qOutcome, questionVerdictClass(qOutcome)] : ["没留下什么", ""];
  if (said.length === 1 && said[0].outcome) to = [`对你说 · ${said[0].outcome}`, said[0].outcome === "划走" || said[0].outcome === "没动静" ? "did" : "said"];
  const meta = [round.steps ? `${round.steps} 步` : "", round.status === "complete" ? "" : status(round)].filter(Boolean).join(" · ");
  const fallbackText = qNote ? (qTarget || qOutcome) : (round.said || status(round)).split("\n")[0];
  const row = h("details", "watch-r", null, [h("summary", null, null, [h("time", null, round.at), h("div", null, null, [
    ...said.flatMap((item) => [
      h("p", "watch-push", null, rich(item.text)),
      said.length > 1 && item.outcome ? h("p", "watch-sub", `去向：${item.outcome}`) : null,
    ]),
    h("p", null, null, [h("span", "watch-who", round.label), document.createTextNode(did.length || said.length ? "" : fallbackText)]),
    qNote && (did.length || said.length) ? h("p", "watch-sub", `回看结果：${qNote}`) : null,
    did.length ? h("ul", "watch-left", null, did.map((item) => h("li", null, null, [h("span", null, LEFT[item.kind]),
      h("span", null, null, item.text ? rich(item.text) : [document.createTextNode(item.path)])]))) : null,
    meta ? h("p", "watch-sub", meta) : null,
  ]), h("span", `watch-to watch-to--${to[1]}`, to[0])])]);
  row.addEventListener("toggle", () => { if (row.open && row.childElementCount === 1) row.append(roundBody(data, round, query)); });
  return row;
}

function quietLine(item) {
  const line = h("div", null, null, [h("time", null, item.at), h("span", null, item.source), h("span", null, item.title)]);
  line.title = item.why || "值班员没有写理由";
  return line;
}

// 只记了一笔的事不逐条占行：两件要紧事之间的折成一行，点开才按需拉取明细。
function quietRow(group, date, query) {
  const names = [...group.counts].sort((a, b) => b[1] - a[1]).map(([source, total]) => `${source} ${total}`).join("、");
  const body = h("div", "watch-more", null, group.items.length
    ? group.items.map(quietLine)
    : [h("p", "watch-why", "点开后读取明细…")]);
  const details = h("details", "watch-r watch-r--quiet", null, [
    h("summary", null, null, [h("time"), h("p", "watch-fold", `${group.total} 件只记了一笔：${names}`)]),
    body,
  ]);
  if (!group.items.length && group.fromSeq != null) {
    let loaded = false;
    const loadPage = async (offset, replace) => {
      try {
        const res = await query("log_verdicts", { date, start: group.fromSeq, end: group.toSeq, offset, limit: 200 }, { cache: "memory" });
        const lines = (res?.items ?? []).map(quietLine);
        const more = res?.next_offset != null
          ? button("watch-more", `继续加载（剩余 ${(res.total ?? group.total) - res.next_offset} 条）`, () => {
              more.disabled = true;
              more.textContent = "正在读取…";
              void loadPage(res.next_offset, false).finally(() => more.remove());
            })
          : null;
        if (replace) body.replaceChildren(...lines, ...(more ? [more] : []));
        else {
          body.append(...lines);
          if (more) body.append(more);
        }
        if (replace && !lines.length) body.replaceChildren(h("p", "watch-why", "这一段没有可展示的记录"));
      } catch (error) {
        body.replaceChildren(h("p", "watch-why", `读取失败：${error instanceof Error ? error.message : error}`));
      }
    };
    details.addEventListener("toggle", () => {
      if (details.open && !loaded) {
        loaded = true;
        body.replaceChildren(h("p", "watch-why", "正在读取…"));
        void loadPage(0, true);
      }
    });
  }
  return details;
}

// 这一天的流水，新的在上：接下来要回来的时刻、你们的对话、后台回合、要紧的事件、各来源报告的状态变化。
function ledgerView(data, query) {
  const rows = [];
  const pushed = allRounds(data).flatMap((round) => round.left.filter((item) => item.kind === "said").map((item) => item.text.slice(0, 40)));
  for (const round of allRounds(data)) rows.push({ at: round.at, rank: 2, node: roundRow(data, round, query) });
  for (const row of data.talk) {
    if (row.kind === "push" && pushed.some((text) => row.text.startsWith(text))) continue;
    const outLabel = row.outcome ? `对你说 · ${row.outcome}` : "对你说";
    const outClass = row.outcome === "划走" || row.outcome === "没动静" ? "watch-to" : "watch-to watch-to--said";
    rows.push({ at: row.at, rank: 3, node: h("div", "watch-r", null, [h("time", null, row.at),
      row.kind === "push" ? h("p", "watch-push", null, rich(row.text)) : h("p", "watch-you", null, [h("span", "watch-who", "你"), document.createTextNode(row.text)]),
      row.kind === "push" ? h("span", outClass, outLabel) : null]) });
  }
  for (const lane of data.lanes) for (const segment of lane.segments) {
    if (segment.at !== "00:00") rows.push({ at: segment.at, rank: 0, node: h("div", "watch-mark", null, [h("time", null, segment.at),
      h("span", null, segment.text, [h("small", null, lane.source)])]) });
  }
  for (const tick of data.ticks) {
    for (const note of tick.notes ?? []) {
      const warn = /退回|没看清|没有叫醒|异常/.test(note.text);
      rows.push({ at: tick.at, rank: 0.5, node: h("div", "watch-mark", null, [h("time", null, tick.at),
        h("span", warn ? "watch-soon" : null, null, [...rich(note.text), h("small", null, "系统记事")])]) });
    }
    for (const fail of tick.failures ?? []) {
      rows.push({ at: tick.at, rank: 1.5, node: h("div", "watch-r", null, [h("time", null, tick.at),
        h("p", "watch-soon", `模型失败：${fail.text}`), h("span", "watch-to watch-to--wake", "异常")]) });
    }
  }
  const makeQuiet = () => ({ total: 0, counts: new Map(), fromSeq: null, toSeq: null, items: [], lastAt: null });
  let quiet = makeQuiet();
  const flush = () => {
    if (quiet.total) rows.push({ at: quiet.lastAt, rank: 1, node: quietRow({ ...quiet, items: quiet.items.slice().reverse() }, data.date, query) });
    quiet = makeQuiet();
  };
  for (const item of allVerdicts(data)) {
    if (item.to === "log_summary") {
      quiet.total += Number(item.count || 0);
      for (const [src, cnt] of Object.entries(item.sources ?? {})) {
        quiet.counts.set(src, (quiet.counts.get(src) ?? 0) + Number(cnt || 0));
      }
      if (quiet.fromSeq == null && item.from_seq != null) quiet.fromSeq = item.from_seq;
      if (item.to_seq != null) quiet.toSeq = item.to_seq;
      quiet.lastAt = item.at;
      continue;
    }
    if (item.to === "log") {
      quiet.total += 1;
      quiet.counts.set(item.source, (quiet.counts.get(item.source) ?? 0) + 1);
      quiet.items.push(item);
      quiet.lastAt = item.at;
      continue;
    }
    flush();
    const row = h("details", "watch-r", null, [h("summary", null, null, [h("time", null, item.at),
      h("p", null, null, [h("span", "watch-who", item.source), document.createTextNode(item.title)]),
      h("span", `watch-to watch-to--${item.to}`, item.to === "wake" ? "叫醒了它" : "进了待看")]), h("p", "watch-sub watch-why", item.why || "值班员没有写理由")]);
    rows.push({ at: item.at, rank: 1, node: row });
  }
  flush();
  rows.sort((a, b) => b.at.localeCompare(a.at) || b.rank - a.rank);
  const today = data.date === data.today;
  const next = today ? orders(data.files["WATCH.md"]).wake.filter((item) => item.at?.startsWith(data.date) && item.at.slice(11) > data.now)
    .sort((a, b) => b.at.localeCompare(a.at)).map((item) => h("div", "watch-r watch-r--next", null, [h("time", null, item.at.slice(11)),
      h("p", null, null, [h("span", "watch-who", "它会自己回来"), ...rich(item.title)]), h("span", "watch-to", "今天")])) : [];
  if (!rows.length && !next.length) return h("p", "watch-why", "这一天还没有记录");
  return h("div", "watch-ledger", null, [...next, today ? h("div", "watch-now", `现在 ${data.now}`) : null, ...rows.map((row) => row.node)]);
}

// 嘱托文件按它自己的格式读成条目：行首的方括号是到期日、长期和回来的时刻，其余是原话。
function orders(text) {
  const groups = { wake: [], care: [] };
  let current = null;
  for (const line of String(text ?? "").split("\n")) {
    if (line.startsWith("## ")) { current = line.includes("叫醒") ? groups.wake : groups.care; continue; }
    if (!current || !line.startsWith("- ")) continue;
    let rest = line.slice(2);
    const tags = [];
    for (let match; (match = rest.match(/^\[([^\]]+)\]\s*/));) { tags.push(match[1]); rest = rest.slice(match[0].length); }
    rest = rest.replace(/^到点(叫我|查看|提醒)[：:]\s*/, "");
    const cut = rest.search(/[：:]/);
    const short = cut > 0 && cut <= 18;
    current.push({ title: short ? rest.slice(0, cut) : rest.split(/[，。；（]/)[0], body: short ? rest.slice(cut + 1).trim() : rest,
      until: tags.find((tag) => tag.startsWith("到 "))?.slice(2), at: tags.find((tag) => /^\d{4}-\d\d-\d\d \d\d:\d\d$/.test(tag)),
      when: tags.find((tag) => /^(每天|工作日|周末|周.) \d\d:\d\d$/.test(tag)), long: tags.includes("长期") });
  }
  return groups;
}

function ordersView(data, state) {
  const { wake, care } = orders(data.files["WATCH.md"]);
  const days = (value) => Math.round((new Date(value.slice(0, 10)) - new Date(data.today)) / 864e5);
  const ahead = (value) => { const left = days(value); return left < 0 ? "已过" : left === 0 ? "今天" : left === 1 ? "明天" : `${left} 天后`; };
  const timed = wake.filter((item) => item.at || item.when).sort((a, b) => (a.at ?? "9").localeCompare(b.at ?? "9"));
  const item = (row) => h("details", "watch-item", null, [h("summary", null, null, [h("span", null, null, rich(row.title)),
    h("span", `watch-stat${!row.long && row.until && days(row.until) <= 7 ? " watch-soon" : ""}`, row.long ? "一直有效" : row.until ? `${ahead(row.until)}到期` : "")]),
    h("p", null, null, rich(row.body))]);
  const list = (rows, empty) => rows.length ? h("div", "watch-list", null, rows.map(item)) : h("p", "watch-why", empty);
  const raw = button("watch-more", state.raw ? "收起原文" : "查看原文", () => { state.raw = !state.raw; state.redraw(); });
  raw.setAttribute("aria-expanded", String(Boolean(state.raw)));
  return [
    section("到点它会自己回来", `${timed.length} 条`, [timed.length ? h("div", "watch-ledger watch-agenda", null, timed.map((row) =>
      h("div", "watch-r", null, [h("time", null, row.at ? `${row.at.slice(5, 10)} ${row.at.slice(11)}` : row.when), h("p", null, null, rich(row.body)),
        h("span", "watch-to", row.at ? ahead(row.at) : "")]))) : h("p", "watch-why", "没有定下回来的时刻")]),
    section("出了这些事，它会被叫醒", `${wake.length - timed.length} 条`, [list(wake.filter((row) => !row.at && !row.when), "没有叫醒的条件")]),
    section("这些事不打扰你", `${care.length} 条`, [list(care, "没有留意的条目")]),
    raw, state.raw ? h("pre", "watch-file", data.files["WATCH.md"] || "（空）") : null,
  ];
}

// 便签是它自己写的 Markdown：顶层加粗的一行当小标题，下面的条目各占一行，日期单独一列。
function notesView(text) {
  const out = [];
  let rows = null;
  const open = (title) => { rows = h("div", "watch-ledger watch-notes"); out.push(section(title, "", [rows])); };
  for (const line of String(text ?? "").split("\n")) {
    const item = line.match(/^(\s*)- (.+)/);
    if (!item) continue;
    const head = !item[1] && item[2].match(/^\*\*(.+?)\*\*[：:]?\s*(.*)$/);
    if (head) { open(head[1]); if (!head[2]) continue; }
    if (!rows) open("便签");
    const body = head ? head[2] : item[2];
    const dated = body.match(/^\[?(?:\d{4}-)?(\d\d-\d\d)[^\s\]]*(?: \d\d:\d\d)?\]?\s+(.*)$/);
    rows.append(h("div", "watch-r", null, [h("time", null, dated ? dated[1] : ""), h("p", null, null, rich(dated ? dated[2] : body))]));
  }
  return out.length ? out : [h("p", "watch-why", "便签是空的")];
}

function parseInbox(text) {
  const items = [];
  for (const rawLine of String(text ?? "").split("\n")) {
    const line = rawLine.trim();
    if (!line.startsWith("- ")) continue;
    let body = line.slice(2);
    const returned = body.includes(RETURNED_MARK);
    if (returned) body = body.replace(RETURNED_MARK, "").trim();
    const match = body.match(/^\[(\d{4}-\d\d-\d\d \d\d:\d\d)\]\s+#(\S+)\s+\[([^\]]+)\]\s*(.*)$/);
    if (!match) {
      items.push({ at: "", id: "", source: "", title: body, url: "", reason: "", opaque: body.includes(OPAQUE_MARK), returned, raw: line });
      continue;
    }
    const [, at, id, source, tail] = match;
    const segs = tail.split("｜");
    const opaque = segs.some((seg) => seg.trim() === OPAQUE_MARK);
    const reasons = segs.slice(1).filter((seg) => seg.trim() && seg.trim() !== OPAQUE_MARK).map((seg) => seg.trim());
    let title = segs[0].trim();
    let url = "";
    const urlMatch = title.match(/\s+(https?:\/\/\S+)$/);
    if (urlMatch) {
      url = urlMatch[1];
      title = title.slice(0, urlMatch.index).trim();
    }
    items.push({ at, id, source, title, url, reason: reasons.join("；"), opaque, returned, raw: line });
  }
  return items;
}

function inboxTabView(text, state) {
  const items = parseInbox(text);
  const raw = button("watch-more", state.inboxRaw ? "收起原文" : "查看原文", () => { state.inboxRaw = !state.inboxRaw; state.redraw(); });
  raw.setAttribute("aria-expanded", String(Boolean(state.inboxRaw)));
  if (!items.length) {
    return [h("p", "watch-why", "待看列表是空的"), raw, state.inboxRaw ? h("pre", "watch-file", text || "（空）") : null];
  }
  const rows = items.map((item) => {
    const flag = item.returned ? ["已放回", "wake"] : item.opaque ? ["只有占位", "inbox"] : [item.id ? `#${item.id}` : "", ""];
    const subParts = [
      item.returned ? "上一轮没看到内容就划掉了，已放回" : "",
      item.opaque && !item.returned ? OPAQUE_MARK : "",
      item.reason || "",
    ].filter(Boolean);
    const details = [];
    if (item.url) {
      const link = h("a", "watch-more", item.url);
      link.href = item.url;
      link.target = "_blank";
      link.rel = "noopener noreferrer";
      details.push(h("p", "watch-sub", null, [link]));
    }
    if (item.reason) details.push(h("p", "watch-why", item.reason));
    if (item.raw) details.push(h("p", "watch-sub watch-stat", item.raw));
    const head = h("div", null, null, [
      h("p", null, null, [item.source ? h("span", "watch-who", item.source) : null, ...rich(item.title)]),
      subParts.length ? h("p", `watch-sub${item.returned || item.opaque ? " watch-soon" : ""}`, subParts.join(" · ")) : null,
    ]);
    const right = h("span", `watch-to${flag[1] ? ` watch-to--${flag[1]}` : ""}`, flag[0]);
    if (!details.length) return h("div", "watch-r", null, [h("time", null, item.at ? item.at.slice(5) : ""), head, right]);
    return h("details", "watch-r", null, [h("summary", null, null, [h("time", null, item.at ? item.at.slice(5) : ""), head, right]),
      h("div", "watch-round-body", null, details)]);
  });
  return [section("待看列表", `${items.length} 条`, [h("div", "watch-ledger watch-agenda", null, rows)]),
    raw, state.inboxRaw ? h("pre", "watch-file", text || "（空）") : null];
}

function kindTagClass(kind) {
  if (kind === "试" || kind === "改") return "watch-tag watch-tag--focus";
  if (kind === "查") return "watch-tag watch-tag--warn";
  return "watch-tag";
}

function dueText(due, daysLeft) {
  if (!due) return ["待定", false];
  const mmdd = due.slice(5, 10);
  if (daysLeft != null && daysLeft < 0) return [`${mmdd} 已过期`, true];
  if (daysLeft === 0) return ["今天到期", true];
  if (daysLeft === 1) return ["明天到期", false];
  return [`${mmdd} 到期`, false];
}

function changeDiffNode(block) {
  const before = (block.before ?? []).join("；") || "（没有）";
  const after = (block.after ?? []).join("；") || "（没有）";
  return h("div", "watch-diff", null, [
    h("span", null, `${block.date} 前`), h("span", null, null, rich(before)),
    h("span", null, `${block.date} 后`), h("span", null, null, rich(after)),
  ]);
}

function ledgerTabView(data, state) {
  const ledger = data.ledger ?? {};
  const metrics = ledger.metrics ?? { defs: [], snapshots: [] };
  const active = ledger.active ?? [];
  const waiting = ledger.waiting ?? [];
  const unseen = ledger.unseen ?? [];
  const changes = ledger.changes ?? [];
  const patterns = ledger.patterns ?? { total: 0, due_recheck: 0, by_status: {}, items: [] };
  const archive = ledger.archive ?? { total: 0, by_result: {}, items: [] };
  const studyLoop = Array.isArray(data.loops) ? data.loops.find((loop) => loop && loop.name === "study") : null;
  const out = [];

  if (metrics.snapshots?.length || metrics.defs?.length) {
    const latest = metrics.snapshots?.[0];
    const cards = latest?.clauses?.length
      ? latest.clauses.map((c) => h("div", "watch-usage-card", null, [
          h("p", "watch-metric-head", null, rich(c.head)),
          c.detail ? h("p", "watch-metric-detail", null, rich(c.detail)) : null,
        ]))
      : (metrics.defs ?? []).map((d) => h("div", "watch-usage-card", null, [
          h("p", "watch-metric-head", d.name),
          d.detail ? h("p", "watch-metric-detail", null, rich(d.detail)) : null,
        ]));
    const foldItems = [
      ...(metrics.defs ?? []).map((d) => h("li", null, null, [
        h("span", "watch-key", d.name),
        h("span", null, null, [...rich(d.detail), d.guard ? h("small", "watch-why", ` → 看住那一头：${d.guard}`) : null]),
      ])),
      ...(metrics.snapshots ?? []).slice(1).map((snap) => h("li", null, null, [
        h("span", "watch-key", snap.date),
        h("span", null, null, rich(snap.text)),
      ])),
    ];
    out.push(section("我在数的", latest ? latest.date : `${metrics.defs.length} 项`, [
      h("div", "watch-usage-bar watch-metrics", null, cards),
      foldItems.length ? h("details", "watch-fold", null, [h("summary", null, "指标口径与历史快照"), h("ul", "watch-env", null, foldItems)]) : null,
    ]));
  }

  const c = ledger.counts ?? {};
  const kindSummary = [[c.guess, "猜"], [c.try, "试"], [c.change, "改"], [c.say, "说"], [c.check, "查"], [c.join, "拼"]]
    .filter(([n]) => n > 0).map(([n, k]) => `${n} ${k}`).join(" · ");
  const activeRows = active.map((item) => {
    const [when, soon] = dueText(item.due, item.days_left);
    const title = item.kind === "查" ? item.text.split(/[：:]/, 1)[0]
      : item.kind === "试" && item.parts?.[0]?.label === "主题" ? item.parts[0].value
      : item.text;
    const right = item.visits != null ? `${item.visits} 轮` : item.looks ? `回看 ${item.looks} 回` : "展开";
    const meta = [
      item.due ? `到期 ${item.due}` : "",
      item.looks ? `已回看 ${item.looks} 回` : "尚未回看",
      item.count > 1 ? `文件中出现 ${item.count} 次` : "",
      item.verdict ? `待归档结论：${item.verdict}` : "",
    ].filter(Boolean).join(" · ");
    const bodyNodes = [
      item.parts?.length
        ? h("ul", "watch-left", null, item.parts.filter((p) => p.label !== "主题").map((p) =>
            h("li", null, null, [h("span", null, p.label), h("span", null, null, rich(p.value))])))
        : h("p", "watch-said", null, rich(item.text)),
      item.kind === "改" && changes[0] ? changeDiffNode(changes[0]) : null,
      h("p", "watch-sub", meta),
    ];
    return h("details", "watch-r", null, [
      h("summary", null, null, [
        h("time", soon ? "watch-soon" : null, when),
        h("p", null, null, [
          h("span", kindTagClass(item.kind), item.kind),
          ...rich(title),
          item.count > 1 ? h("span", "watch-stat", ` ×${item.count}`) : null,
        ]),
        h("span", `watch-to${soon ? " watch-soon" : ""}`, right),
      ]),
      h("div", "watch-round-body", null, bodyNodes),
    ]);
  });
  out.push(section("正在看的", kindSummary || `${active.length} 条`, [
    activeRows.length ? h("div", "watch-ledger watch-agenda", null, activeRows) : h("p", "watch-why", "眼下没有未结账条目"),
  ]));

  if (waiting.length || unseen.length) {
    const queueRows = [
      ...waiting.map((w) => h("div", "watch-r", null, [
        h("time", null, "等回音"),
        h("p", null, null, [h("span", "watch-tag", w.kind), ...rich(w.text)]),
        h("span", "watch-to", w.days_left != null ? (w.days_left <= 0 ? "待对账" : `剩 ${w.days_left} 天`) : w.due),
      ])),
      ...unseen.map((u) => h("div", "watch-r", null, [
        h("time", "watch-soon", "未看清"),
        h("p", null, null, [h("span", "watch-tag watch-tag--warn", u.source || "占位"), ...rich(u.text)]),
        h("span", "watch-to watch-soon", u.at ? u.at.slice(5) : u.date),
      ])),
    ];
    out.push(section("等回音与未看清", `${waiting.length + unseen.length} 条`, [h("div", "watch-ledger watch-agenda", null, queueRows)]));
  }

  if (patterns.items?.length || studyLoop?.last_run) {
    const pItems = patterns.items ?? [];
    const studyLast = studyLoop?.last_run ?? null;
    const studyStateText = studyLast
      ? (studyLast.status && studyLast.status !== "complete"
          ? `${studyLast.status}${studyLast.outcome ? `/${studyLast.outcome}` : ""}`
          : (studyLast.outcome || studyLast.status))
      : "";
    const pHeadStat = [
      pItems.length ? `${pItems.length} 条活跃` : "暂无记录",
      patterns.due_recheck ? `${patterns.due_recheck} 条待复验` : "",
      studyLast ? `最近研究：${studyStateText} · ${studyLast.model_calls ?? "?"}步 · ${studyLast.duration_s ?? "?"}s` : "",
    ].filter(Boolean).join(" · ");
    const pRows = pItems.map((p) => {
      const due = p.days_left != null && p.days_left <= 0;
      const statusCls = p.status === "受质疑" ? "watch-tag watch-tag--warn" : "watch-tag";
      const right = p.recheck ? (due ? `待复验 ${p.recheck.slice(5)}` : `复验 ${p.recheck.slice(5)}`) : p.updated;
      const bodyParts = [
        p.scope ? h("p", "watch-sub", `适用：${p.scope}`) : null,
        p.evidence ? h("p", "watch-said", null, [h("strong", null, "证据："), ...rich(p.evidence)]) : null,
        p.limits ? h("p", "watch-sub", `限制：${p.limits}`) : null,
        p.counterexample ? h("p", "watch-sub", `反例：${p.counterexample}`) : null,
        p.alternatives ? h("p", "watch-sub", `竞争解释：${p.alternatives}`) : null,
        p.impact ? h("p", "watch-sub", `判断影响：${p.impact}`) : null,
        p.next_check ? h("p", "watch-sub", `下次验证：${p.next_check}`) : null,
      ].filter(Boolean);
      return h("details", "watch-r", null, [
        h("summary", null, null, [
          h("time", due ? "watch-soon" : null, p.id),
          h("p", null, null, [h("span", statusCls, p.status), ...rich(p.title)]),
          h("span", `watch-to${due ? " watch-soon" : ""}`, right),
        ]),
        h("div", "watch-round-body", null, bodyParts),
      ]);
    });
    const studyMeta = studyLast
      ? h("p", "watch-why", [
          `最近 study（${String(studyLast.at || "").slice(5, 16).replace("T", " ")}）：`,
          `${studyLast.reasoning_effort || "default"} · ${studyLast.model_calls ?? 0}步/${studyLast.query_calls ?? 0}查`,
          studyLast.input_tokens ? ` · 输入 ${Math.round(Number(studyLast.input_tokens) / 1000)}k` : "",
          studyLast.summary ? ` · ${studyLast.summary}` : "",
        ].join(""))
      : null;
    out.push(h("details", "watch-box", null, [
      h("summary", null, null, [
        h("span", null, "行为规律（study）"),
        h("span", "watch-stat", pHeadStat),
      ]),
      pRows.length ? h("div", "watch-ledger watch-agenda", null, pRows) : h("p", "watch-why", "尚无活跃行为规律"),
      studyMeta,
    ]));
  }

  if (changes.length) {
    out.push(h("details", "watch-fold", null, [
      h("summary", null, `开口规矩改动记录（${changes.length} 次）`),
      h("div", null, null, changes.map(changeDiffNode)),
    ]));
  }

  const statSummary = Object.entries(archive.by_result ?? {}).map(([k, v]) => `${k} ${v}`).join(" · ");
  out.push(h("details", "watch-box", null, [
    h("summary", null, null, [
      h("span", null, "已结账 / 沉淀"),
      h("span", "watch-stat", archive.total ? `共 ${archive.total} 条${statSummary ? ` · ${statSummary}` : ""}` : "暂无记录"),
    ]),
    archive.items?.length
      ? h("div", "watch-ledger watch-agenda", null, archive.items.map((row) => h("div", "watch-r", null, [
          h("time", null, row.date.slice(5)),
          h("p", null, null, [h("span", kindTagClass(row.kind), row.kind), ...rich(row.text)]),
          h("span", `watch-to${row.result === "押中" || row.result === "接成来源" || row.result === "留下" || row.result === "点开" || row.result === "看了" ? " watch-to--said" : row.result === "押错" || row.result === "改回" ? " watch-to--wake" : ""}`, row.result),
        ])))
      : h("p", "watch-why", "还没有已结账条目", null),
  ]));

  const raw = button("watch-more", state.ledgerRaw ? "收起原文" : "查看原文", () => { state.ledgerRaw = !state.ledgerRaw; state.redraw(); });
  raw.setAttribute("aria-expanded", String(Boolean(state.ledgerRaw)));
  out.push(raw, state.ledgerRaw ? h("pre", "watch-file", data.files?.["questions.md"] || "（空）") : null);
  return out;
}

function usageView(data) {
  const card = (label, group, empty) => h("div", "watch-usage-card", null, [h("b", null, label),
    group?.total?.calls ? usageList(group.models) : h("p", "watch-why", empty)]);
  return h("div", "watch-usage-bar", null, [card("值班员", data.usage?.watcher, "还没有调用记录"), card("主 Agent（被叫醒时）", data.usage?.agent, "这一天没有叫醒")]);
}

function mount(host, context) {
  const state = { data: null, tab: "today", raw: false, ledgerRaw: false, inboxRaw: false, redraw: () => {}, error: "", note: "", kicking: false, timer: 0 };
  const shift = (days) => { const day = new Date(`${state.data.date}T00:00:00Z`); day.setUTCDate(day.getUTCDate() + days); load(day.toISOString().slice(0, 10)); };
  function draw() {
    if (state.error) return host.replaceChildren(h("p", "watch-why", state.error));
    if (!state.data) return host.replaceChildren(h("p", "watch-why", "正在读取…"));
    const data = state.data;
    if (context.panel.size() === "compact") return host.replaceChildren(compactView(data, context.panel));
    const next = button("watch-nav", "›", () => shift(1), "后一天");
    next.disabled = data.date >= data.today;
    const lc = data.ledger?.counts ?? {};
    const ledgerBadge = (lc.total_active ?? 0) + (lc.waiting ?? 0) + (lc.unseen ?? 0);
    const inboxBadge = parseInbox(data.files?.["inbox.md"]).length;
    const tabCounts = { ledger: ledgerBadge, "inbox.md": inboxBadge };
    const tabs = TABS.map(([key, label]) => {
      const node = button("watch-tab", label, () => { state.tab = key; draw(); });
      if (tabCounts[key]) node.append(h("small", null, String(tabCounts[key])));
      node.setAttribute("aria-selected", String(state.tab === key));
      return node;
    });
    state.redraw = draw;
    const running = Boolean(data.busy) || allRounds(data).some((round) => round.status === "进行中");
    const watchEnabled = data.watch_enabled !== false;
    const hasLoopsField = Array.isArray(data.loops);
    const enabledLoops = (hasLoopsField ? data.loops : []).filter((loop) => loop && loop.enabled && loop.name);
    const loopButtons = enabledLoops.map((loop) => [loop.name, loop.label || loop.name]);
    const hasChainLoop = enabledLoops.some((loop) => loop.schedule !== "manual" && loop.name !== "study");
    const runTargets = hasLoopsField
      ? [...loopButtons, ...(hasChainLoop ? [["loops", "全链重跑"]] : []), ["inbox", "过一眼待看"], ["question", "回看一行"]]
      : [["review", "现在复盘"], ["dream", "整理记忆"], ["inbox", "过一眼待看"], ["question", "回看一行"]];
    const runNote = state.note || (!watchEnabled ? "值班未开启" : (data.busy && data.running_kind ? `正在运行：${data.running_kind}` : ""));
    const runs = data.date === data.today ? h("div", "watch-runs", null, runTargets.map(([kind, label]) => {
      const node = button("watch-run", label, () => kick(kind));
      node.disabled = !watchEnabled || running || state.kicking;
      return node;
    }).concat(runNote ? [h("span", "watch-why", runNote)] : [])) : null;
    const body = state.tab === "today" ? [h("p", "watch-lede", lede(data)), runs, ledgerView(data, context.query), section("用量", "", [usageView(data)])]
      : state.tab === "ledger" ? ledgerTabView(data, state)
      : state.tab === "WATCH.md" ? ordersView(data, state)
      : state.tab === "notes.md" ? notesView(data.files["notes.md"])
      : state.tab === "inbox.md" ? inboxTabView(data.files["inbox.md"], state)
      : [h("pre", "watch-file", data.files[state.tab] || "（空）")];
    host.replaceChildren(h("div", "watch-page", null, [
      h("header", "watch-head", null, [button("watch-nav", "‹", () => shift(-1), "前一天"), h("b", null, data.date), next]),
      h("div", "watch-tabs", null, tabs), ...body]));
  }
  async function load(date) {
    try {
      state.data = await context.query("day", date ? { date } : {}, { cache: "none" });
      state.error = "";
    } catch (error) {
      state.error = `读取失败：${error instanceof Error ? error.message : error}`;
    }
    draw();
    // 有回合在跑、而且没有哪一行被点开在看时，隔几秒重读一次，让"进行中"自己变成结果
    clearTimeout(state.timer);
    if (state.data?.date === state.data?.today && (Boolean(state.data?.busy) || allRounds(state.data ?? { ticks: [] }).some((round) => round.status === "进行中"))) {
      state.timer = setTimeout(() => { if (!host.querySelector("details.watch-r[open]")) void load(); else state.timer = setTimeout(() => void load(), 15000); }, 6000);
    }
  }
  async function kick(kind) {
    state.kicking = true; state.note = ""; draw();
    try {
      const result = await context.query("run", { kind }, { cache: "none" });
      state.note = result.status === "busy" ? "已经有一轮在跑，等它结束再试" : "已开始，下面会出现一行「进行中」";
    } catch (error) {
      state.note = `没有启动：${error instanceof Error ? error.message : error}`;
    }
    state.kicking = false;
    await load();
  }
  const stops = [context.onInvalidate(draw), context.onShown(() => load(state.data?.date === state.data?.today ? undefined : state.data?.date))];
  draw();
  void load();
  return () => { clearTimeout(state.timer); for (const stop of stops) stop(); host.replaceChildren(); };
}

const panel = {
  label: "值班",
  iconSvg: ICON,
  async status({ query }) {
    const data = await query("status", {}, { cache: "none" });
    return data?.has_ticks ? { text: `今天说了 ${data.said ?? 0} 句` } : null;
  },
  mount,
};

export default { slots: { "sidebar.panels": panel } };
