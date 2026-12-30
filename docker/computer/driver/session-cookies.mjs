import { randomUUID } from "node:crypto";
import { mkdir, readFile, rename, rm, writeFile } from "node:fs/promises";
import { dirname } from "node:path";

// 在浏览器级连接上省略 browserContextId，Storage 只访问默认 profile，不遍历匿名 Context。
function isSessionCookie(cookie) {
  return (cookie?.session === true || cookie?.expires === -1) && !cookie.browserContextId;
}

export async function saveSessionCookies(connection, file) {
  const temporary = `${file}.${randomUUID()}`;
  try {
    const { cookies } = await connection.send("Storage.getCookies", {}, undefined, 3000);
    // 注销后也要用空数组替换旧快照。
    const data = JSON.stringify(cookies.filter(isSessionCookie));
    await mkdir(dirname(file), { recursive: true, mode: 0o700 });
    await writeFile(temporary, data, { flag: "wx", mode: 0o600 });
    await rename(temporary, file);
  } catch {
    await rm(temporary, { force: true }).catch(() => {});
    console.warn("Computer session cookie save failed");
  }
}

function cookieKey({ name, domain, path, partitionKey }) {
  return JSON.stringify([name, domain, path, partitionKey]);
}

export async function restoreSessionCookies(connection, file) {
  try {
    const saved = JSON.parse(await readFile(file, "utf8")).filter(isSessionCookie);
    if (!saved.length) return;
    // 意外退出时快照可能落后于 profile，不能覆盖 Chromium 已载入的新 Cookie。
    const current = await connection.send("Storage.getCookies", {}, undefined, 3000);
    const existing = new Set(current.cookies.map(cookieKey));
    const cookies = saved
      .filter(cookie => !existing.has(cookieKey(cookie)) && !cookie.partitionKeyOpaque)
      // 不传 expires，恢复后仍是会话 Cookie。保留分区，不能把分区 Cookie 降为普通 Cookie。
      .map(({ name, value, domain, path, secure, httpOnly, sameSite, partitionKey }) =>
        ({ name, value, domain, path, secure, httpOnly, sameSite, partitionKey }));
    if (!cookies.length) return;
    const set = batch => connection.send("Storage.setCookies", { cookies: batch }, undefined, 3000);
    try {
      await set(cookies);
    } catch {
      // 一条不兼容可能导致整批被拒。只报告数量，CDP 错误文本可能带有 Cookie 内容。
      const results = await Promise.allSettled(cookies.map(cookie => set([cookie])));
      const failed = results.filter(result => result.status === "rejected").length;
      if (failed) console.warn(`Computer skipped ${failed} session cookies`);
    }
  } catch (error) {
    if (error.code !== "ENOENT") console.warn("Computer session cookie restore failed");
  }
}
