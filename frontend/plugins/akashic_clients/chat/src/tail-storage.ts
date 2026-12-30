// IndexedDB 只存协议原文，展示副本里的 display: "part" 不回写。通过复合索引淘汰，不读取其他会话正文。
const STORE = "tails";
const MAX_BYTES = 16 * 1024 * 1024;
const MAX_SESSIONS = 18;
type RawPage = {
  version: number; through_seq: number; before_seq: number | null; has_more: boolean; deleted?: boolean;
  items: { id: string; seq: number; actor: string; body: { kind: string; truncated?: boolean } }[];
};
type Entry = { payload: RawPage; bytes: number; used: number };
let database: Promise<IDBDatabase> | undefined;

function openDatabase() {
  return database ??= new Promise<IDBDatabase>((resolve, reject) => {
    const request = indexedDB.open("akashic.chat.history", 1);
    request.onupgradeneeded = () => {
      request.result.createObjectStore(STORE).createIndex("lru", ["used", "bytes"]);
    };
    request.onerror = () => reject(request.error);
    request.onsuccess = () => {
      const db = request.result;
      db.onversionchange = () => { db.close(); database = undefined; };
      db.onclose = () => { database = undefined; };
      resolve(db);
    };
  }).catch((error: unknown) => {
    // 拒绝的 Promise 不能留在缓存里，下一次切会话可重新打开。
    database = undefined;
    throw error;
  });
}

function trim(store: IDBObjectStore) {
  const scan = store.index("lru").openKeyCursor(null, "prev");
  let count = 0, bytes = 0;
  scan.onsuccess = () => {
    const cursor = scan.result;
    if (!cursor) return;
    bytes += (cursor.key as number[])[1];
    if (++count > MAX_SESSIONS || bytes > MAX_BYTES) store.delete(cursor.primaryKey);
    cursor.continue();
  };
}

// 同一事务内读改写，跨标签页的追加、展开与淘汰也按顺序完成。存储被禁用或配额不足时继续用内存。
async function update(sessionId: string, change?: "touch" | ((page?: RawPage) => RawPage | undefined)) {
  try {
    const db = await openDatabase();
    return await new Promise<RawPage | undefined>((resolve) => {
      const tx = db.transaction(STORE, change ? "readwrite" : "readonly");
      const store = tx.objectStore(STORE);
      const request = store.get(sessionId);
      tx.onabort = () => resolve(undefined);
      request.onsuccess = () => {
        const entry = request.result as Entry | undefined;
        const page = entry?.payload;
        resolve(page);
        if (!change) return;
        if (change === "touch") {
          if (entry) store.put({ ...entry, used: Date.now() }, sessionId);
          return;
        }
        const payload = change(page);
        if (!payload || payload === page) return;
        const bytes = new TextEncoder().encode(JSON.stringify(payload)).length;
        if (bytes > MAX_BYTES) { store.delete(sessionId); return; }
        store.put({ payload, bytes, used: Date.now() }, sessionId);
        trim(store);
      };
    });
  } catch { return undefined; }
}

export function readTailSnapshot(sessionId: string) {
  // 部分 WebView 打开数据库会长期阻塞，不让它挡住 HTTP。
  return Promise.race([update(sessionId), new Promise<undefined>((resolve) => window.setTimeout(resolve, 100))]);
}

// 内存命中也要更新最近访问时间，悬停预读只读，不改变淘汰顺序。
export function writeTailSnapshot(sessionId: string, payload?: unknown) {
  if (payload === undefined) return void update(sessionId, "touch");
  const next = payload as RawPage;
  void update(sessionId, (page) => {
    if (!page || page.through_seq < next.through_seq) return next;
    if (page.through_seq > next.through_seq) return page;
    const full = new Map(page.items.filter((row) => row.body.kind === "tool_result" && !row.body.truncated)
      .map((row) => [row.id, row]));
    return { ...next, items: next.items.map((row) => {
      const saved = full.get(row.id);
      return row.body.kind === "tool_result" && row.body.truncated && saved?.seq === row.seq ? saved : row;
    }) };
  });
}

export function appendTailSnapshot(sessionId: string, rows: unknown[], throughSeq: number, afterSeq = -1) {
  void update(sessionId, (page) => {
    const previous = page?.through_seq ?? -1;
    if (previous >= throughSeq || previous < afterSeq) return;
    const merged = [...(page?.items ?? []), ...(rows as RawPage["items"]).filter((row) => row.seq > previous)];
    let start = Math.max(0, merged.length - 50);
    const floor = Math.max(0, merged.length - 80);
    while (start > floor && (merged[start].actor !== "user" || merged[start].body.kind !== "input")) start--;
    const items = merged.slice(start);
    if (!items.length) return;
    const hasMore = page?.has_more === true || start > 0;
    return { ...page, version: 2, items, through_seq: throughSeq, has_more: hasMore, before_seq: hasMore ? items[0].seq : null };
  });
}

export function saveToolMessage(sessionId: string, id: string, row: unknown) {
  void update(sessionId, (page) => {
    if (!page?.items.some((item) => item.id === id)) return;
    return { ...page, items: page.items.map((item) => item.id === id ? row as RawPage["items"][number] : item) };
  });
}

export function removeTailSnapshot(sessionId: string) {
  void openDatabase().then((db) => db.transaction(STORE, "readwrite").objectStore(STORE).delete(sessionId)).catch(() => {});
}
