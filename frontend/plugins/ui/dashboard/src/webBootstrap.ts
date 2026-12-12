import { bytesToHex } from "@noble/hashes/utils.js";
import { sha256 } from "@noble/hashes/sha2.js";

export interface WebModulePayload {
  pluginId: string;
  generationId: string;
  themeOnly?: boolean;
  bundleSha256?: string | null;
  bundleStyleSha256?: string | null;
  module: string | null;
  moduleSha256: string;
  moduleBytes: number;
  stylesheet: string;
  stylesheetSha256: string | null;
  stylesheetBytes: number;
  requires: string[];
  provides: string[];
  contractDigests: Record<string, string>;
  contractSha256: string;
}

export interface WebUiBootstrap {
  schemaVersion: 1;
  hostProtocolVersion: number;
  snapshotId: string;
  catalogId: string;
  assistantName: string;
  modules: WebModulePayload[];
}

/** Load providers before consumers so inherited CSS follows the mount tree. */
export function activationOrder(modules: WebModulePayload[]): WebModulePayload[] {
  const provider = new Map<string, WebModulePayload>();
  for (const module of modules) {
    for (const mountId of module.provides) {
      if (provider.has(mountId)) throw new Error(`duplicate Web mount provider: ${mountId}`);
      provider.set(mountId, module);
    }
  }
  const pending = new Set(modules);
  const ordered: WebModulePayload[] = [];
  while (pending.size) {
    const ready = modules.filter((module) => pending.has(module) && module.requires.every((mountId) => {
      const dependency = provider.get(mountId);
      // 模块先声明再使用自己的子挂载点，不构成跨模块依赖。
      return dependency === module || dependency === undefined || !pending.has(dependency);
    }));
    if (!ready.length) throw new Error("Web UI mount dependencies contain a cycle");
    for (const module of ready) {
      pending.delete(module);
      ordered.push(module);
    }
  }
  return ordered;
}

export function parseBootstrap(value: unknown): WebUiBootstrap {
  if (!isRecord(value) || value.schemaVersion !== 1 || typeof value.snapshotId !== "string"
    || !value.snapshotId || typeof value.catalogId !== "string" || !/^[0-9a-f]{64}$/.test(value.catalogId)
    || !Array.isArray(value.modules)) {
    throw new Error("Web UI bootstrap is invalid");
  }
  const modules = value.modules.map((raw, index): WebModulePayload => {
    if (!isRecord(raw)
      || typeof raw.pluginId !== "string" || !raw.pluginId
      || typeof raw.generationId !== "string" || !raw.generationId
      || (raw.bundleSha256 != null ? raw.module !== null : typeof raw.module !== "string")
      || typeof raw.moduleSha256 !== "string" || !/^[0-9a-f]{64}$/.test(raw.moduleSha256)
      || typeof raw.moduleBytes !== "number" || !Number.isSafeInteger(raw.moduleBytes) || raw.moduleBytes < 1
      || typeof raw.stylesheet !== "string"
      || (raw.stylesheetSha256 !== null
        && (typeof raw.stylesheetSha256 !== "string" || !/^[0-9a-f]{64}$/.test(raw.stylesheetSha256)))
      || typeof raw.stylesheetBytes !== "number"
      || !Number.isSafeInteger(raw.stylesheetBytes)
      || raw.stylesheetBytes < 0
      || !stringList(raw.requires) || !stringList(raw.provides)
      || !digestRecord(raw.contractDigests)
      || typeof raw.contractSha256 !== "string"
      || !/^[0-9a-f]{64}$/.test(raw.contractSha256)) {
      throw new Error(`Web UI module ${index} is invalid`);
    }
    return raw as unknown as WebModulePayload;
  });
  if (new Set(modules.map((item) => item.pluginId)).size !== modules.length) {
    throw new Error("Web UI bootstrap contains duplicate modules");
  }
  const assistantName = typeof value.assistantName === "string" && value.assistantName.trim()
    ? value.assistantName.trim()
    : "Akashic";
  const hostProtocolVersion = typeof value.hostProtocolVersion === "number" && Number.isSafeInteger(value.hostProtocolVersion) && value.hostProtocolVersion >= 1
    ? value.hostProtocolVersion
    : 1;
  return { schemaVersion: 1, hostProtocolVersion, snapshotId: value.snapshotId, catalogId: value.catalogId, assistantName, modules };
}

function verifyAsset(content: string, bytes: number, digest: string): void {
  const encoded = new TextEncoder().encode(content);
  if (encoded.byteLength !== bytes) throw new Error("Web UI asset byte count mismatch");
  const actual = bytesToHex(sha256(encoded));
  if (actual !== digest) throw new Error("Web UI asset digest mismatch");
}

// 大字节校验优先用原生 SubtleCrypto：纯 JS noble 在降速设备上哈希整段模块要花
// 数百毫秒主线程；subtle 在浏览器内部线程算且不阻塞激活链。非安全上下文
// （如局域网裸 HTTP 入口）没有 subtle，回落 noble，校验语义不变。
export async function verifyAssetAsync(content: string, bytes: number, digest: string): Promise<void> {
  const encoded = new TextEncoder().encode(content);
  if (encoded.byteLength !== bytes) throw new Error("Web UI asset byte count mismatch");
  const subtle = globalThis.crypto?.subtle;
  const actual = subtle
    ? bytesToHex(new Uint8Array(await subtle.digest("SHA-256", encoded)))
    : bytesToHex(sha256(encoded));
  if (actual !== digest) throw new Error("Web UI asset digest mismatch");
}

export function verifyModuleDescriptor(module: WebModulePayload): void {
  if ((module.bundleSha256 != null && !/^[0-9a-f]{64}$/.test(module.bundleSha256))
    || (module.bundleStyleSha256 != null && (!module.bundleSha256 || !/^[0-9a-f]{64}$/.test(module.bundleStyleSha256)))) {
    throw new Error("Web UI bundle digest is invalid");
  }
  if (module.stylesheetSha256 !== null) {
    verifyAsset(module.stylesheet, module.stylesheetBytes, module.stylesheetSha256);
  } else if (module.stylesheet || module.stylesheetBytes !== 0) {
    throw new Error("stylesheet descriptor is inconsistent");
  }
  const contract = JSON.stringify({
    ...(module.bundleSha256 ? {bundleSha256: module.bundleSha256} : {}),
    contractDigests: module.contractDigests,
    provides: module.provides,
    requires: module.requires,
    ...(module.themeOnly === true ? { themeOnly: true } : {}),
  });
  verifyAsset(contract, new TextEncoder().encode(contract).byteLength, module.contractSha256);
}

function digestRecord(value: unknown): value is Record<string, string> {
  return isRecord(value) && Object.entries(value).every(([contract, digest]) => (
    contract.length > 0 && contract === contract.trim()
      && typeof digest === "string" && /^[0-9a-f]{64}$/.test(digest)
  ));
}

export function isRecord(value: unknown): value is Record<string, unknown> {
  return typeof value === "object" && value !== null && !Array.isArray(value);
}

function stringList(value: unknown): value is string[] {
  return Array.isArray(value)
    && new Set(value).size === value.length
    && value.every((item) => typeof item === "string"
      && /^[a-z][a-z0-9.-]*\.v[1-9][0-9]*$/.test(item));
}

export function sameStrings(left: string[], right: string[]): boolean {
  return left.length === right.length && left.every((item, index) => item === right[index]);
}
