/** 轻量安全的 ANSI SGR 解析器：将 Herdr 终端 ANSI 文本解析为结构化文本段（零 HTML 注入）。 */

export interface AnsiSegment {
  readonly text: string;
  readonly fg?: string;
  readonly bg?: string;
  readonly bold?: boolean;
  readonly dim?: boolean;
  readonly italic?: boolean;
  readonly underline?: boolean;
}

// 适配纸墨深浅主题的 16 色语义映射（避免纯黑/纯白在浅色或深色下失可读性）
const BASE_COLORS: Record<number, string> = {
  30: "var(--ak-ink-primary)",
  31: "var(--ak-color-status-error)",
  32: "var(--ak-color-status-success)",
  33: "var(--ak-color-status-warning)",
  34: "var(--ak-color-status-trace-text)",
  35: "var(--ak-color-action-primary)",
  36: "var(--ak-color-status-trace)",
  37: "var(--ak-ink-secondary)",
  90: "var(--ak-ink-muted)",
  91: "var(--ak-color-status-error)",
  92: "var(--ak-color-status-success)",
  93: "var(--ak-color-status-warning)",
  94: "var(--ak-color-status-trace)",
  95: "var(--ak-color-action-primary)",
  96: "var(--ak-color-status-trace)",
  97: "var(--ak-ink-primary)",
};

const BG_COLORS: Record<number, string> = {
  40: "color-mix(in oklab, var(--ak-ink-primary) 12%, transparent)",
  41: "color-mix(in oklab, var(--ak-color-status-error) 16%, transparent)",
  42: "color-mix(in oklab, var(--ak-color-status-success) 16%, transparent)",
  43: "color-mix(in oklab, var(--ak-color-status-warning) 16%, transparent)",
  44: "color-mix(in oklab, var(--ak-color-status-trace) 16%, transparent)",
  45: "color-mix(in oklab, var(--ak-color-action-primary) 16%, transparent)",
  46: "color-mix(in oklab, var(--ak-color-status-trace) 16%, transparent)",
  47: "color-mix(in oklab, var(--ak-ink-primary) 8%, transparent)",
};

function color256(code: number): string | undefined {
  if (code < 0 || code > 255) return undefined;
  if (code < 8) return BASE_COLORS[30 + code];
  if (code < 16) return BASE_COLORS[90 + (code - 8)];
  if (code >= 232) {
    const shade = 8 + (code - 232) * 10;
    return `rgb(${shade} ${shade} ${shade})`;
  }
  const idx = code - 16;
  const r = Math.floor(idx / 36);
  const g = Math.floor((idx % 36) / 6);
  const b = idx % 6;
  const step = (v: number) => (v === 0 ? 0 : 55 + v * 40);
  return `rgb(${step(r)} ${step(g)} ${step(b)})`;
}

// 匹配 CSI（含 SGR）与 OSC 转义序列
// eslint-disable-next-line no-control-regex
const ESC_RE = /\x1b(?:\[([0-9;?]*)([ -/]*[@-~])|\][^\x07\x1b]*(?:\x07|\x1b\\)|[@-Z\\-_])/g;

export function parseAnsiLines(raw: string): AnsiSegment[][] {
  if (!raw) return [];
  const lines: AnsiSegment[][] = [[]];
  let fg: string | undefined;
  let bg: string | undefined;
  let bold = false;
  let dim = false;
  let italic = false;
  let underline = false;
  let inverse = false;

  const pushText = (chunk: string) => {
    if (!chunk) return;
    const parts = chunk.split("\n");
    for (let i = 0; i < parts.length; i += 1) {
      if (i > 0) lines.push([]);
      const piece = parts[i].replace(/\r/g, "");
      if (!piece) continue;
      const effFg = inverse ? "var(--ak-paper-canvas)" : fg;
      const effBg = inverse ? "var(--ak-ink-primary)" : bg;
      lines[lines.length - 1].push({
        text: piece,
        ...(effFg ? { fg: effFg } : {}),
        ...(effBg ? { bg: effBg } : {}),
        ...(bold ? { bold: true } : {}),
        ...(dim ? { dim: true } : {}),
        ...(italic ? { italic: true } : {}),
        ...(underline ? { underline: true } : {}),
      });
    }
  };

  let lastIdx = 0;
  ESC_RE.lastIndex = 0;
  let match: RegExpExecArray | null;
  while ((match = ESC_RE.exec(raw)) !== null) {
    if (match.index > lastIdx) {
      pushText(raw.slice(lastIdx, match.index));
    }
    lastIdx = ESC_RE.lastIndex;
    const params = match[1];
    const final = match[2];
    if (final !== "m") continue;
    const codes = (params || "0").split(";").map((s) => (s === "" ? 0 : Number.parseInt(s, 10)));
    for (let i = 0; i < codes.length; i += 1) {
      const c = codes[i];
      if (!Number.isFinite(c) || c === 0) {
        fg = undefined;
        bg = undefined;
        bold = false;
        dim = false;
        italic = false;
        underline = false;
        inverse = false;
      } else if (c === 1) {
        bold = true;
      } else if (c === 2) {
        dim = true;
      } else if (c === 3) {
        italic = true;
      } else if (c === 4) {
        underline = true;
      } else if (c === 7) {
        inverse = true;
      } else if (c === 22) {
        bold = false;
        dim = false;
      } else if (c === 23) {
        italic = false;
      } else if (c === 24) {
        underline = false;
      } else if (c === 27) {
        inverse = false;
      } else if (c === 39) {
        fg = undefined;
      } else if (c === 49) {
        bg = undefined;
      } else if (c in BASE_COLORS) {
        fg = BASE_COLORS[c];
      } else if (c in BG_COLORS) {
        bg = BG_COLORS[c];
      } else if (c >= 100 && c <= 107) {
        bg = BG_COLORS[c - 60];
      } else if (c === 38 || c === 48) {
        const isFg = c === 38;
        const mode = codes[i + 1];
        if (mode === 5 && i + 2 < codes.length) {
          const val = color256(codes[i + 2]);
          if (isFg) fg = val;
          else bg = val;
          i += 2;
        } else if (mode === 2 && i + 4 < codes.length) {
          const val = `rgb(${codes[i + 2]} ${codes[i + 3]} ${codes[i + 4]})`;
          if (isFg) fg = val;
          else bg = val;
          i += 4;
        }
      }
    }
  }
  if (lastIdx < raw.length) {
    pushText(raw.slice(lastIdx));
  }
  return lines;
}
