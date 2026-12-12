/** 人体工学拖拽映射常数：平滑磁吸势阱、橡皮筋阻尼与甩手收起阈值。 */
export const RAIL_ERGO = {
  detentLockPx: 6,
  detentRadiusPx: 28,
  detentPower: 1.85,
  rubberC: 0.28,
  rubberMaxPx: 48,
  collapseRatio: 0.54,
  flickVelocityPxMs: 0.55,
  springStiffness: 340,
  springDamping: 30,
} as const;

export type RailDragZone = "normal" | "magnetic" | "rubber" | "collapse";

/**
 * 指针目标宽度 -> 人体工学映射宽度：
 * - 吸附点 ±detentRadiusPx 内：C1 平滑势阱（±detentLockPx 锁定，外围幂次缓入，脱离零跳变）
 * - 低于 minPx：Apple 橡皮筋阻尼 + 降透明度预警，低于 minPx * collapseRatio 标记为即将收起
 */
export function mapErgonomicRailPx(
  unclampedPx: number,
  minPx: number,
  maxPx: number,
  snapTargetPx: number | null,
): { widthPx: number; zone: RailDragZone; opacity: number } {
  if (unclampedPx > maxPx) {
    return { widthPx: maxPx, zone: "normal", opacity: 1 };
  }
  if (snapTargetPx !== null && snapTargetPx >= minPx && snapTargetPx <= maxPx) {
    const delta = unclampedPx - snapTargetPx;
    const absDelta = Math.abs(delta);
    if (absDelta <= RAIL_ERGO.detentRadiusPx) {
      if (absDelta <= RAIL_ERGO.detentLockPx) {
        return { widthPx: snapTargetPx, zone: "magnetic", opacity: 1 };
      }
      const t = (absDelta - RAIL_ERGO.detentLockPx) / (RAIL_ERGO.detentRadiusPx - RAIL_ERGO.detentLockPx);
      const curved = Math.pow(t, RAIL_ERGO.detentPower) * RAIL_ERGO.detentRadiusPx;
      const mapped = Math.min(maxPx, Math.max(minPx, snapTargetPx + Math.sign(delta) * curved));
      return { widthPx: mapped, zone: t < 0.45 ? "magnetic" : "normal", opacity: 1 };
    }
  }
  if (unclampedPx >= minPx) {
    return { widthPx: unclampedPx, zone: "normal", opacity: 1 };
  }
  const under = minPx - unclampedPx;
  const rubber = (RAIL_ERGO.rubberC * under * RAIL_ERGO.rubberMaxPx)
    / (RAIL_ERGO.rubberMaxPx + RAIL_ERGO.rubberC * under);
  const widthPx = Math.max(0, minPx - rubber);
  const willCollapse = unclampedPx <= minPx * RAIL_ERGO.collapseRatio;
  const opacity = willCollapse ? 0.52 : Math.max(0.68, 1 - under / 320);
  return { widthPx, zone: willCollapse ? "collapse" : "rubber", opacity };
}

export interface RailSample {
  widthPx: number;
  at: number;
}

export interface RailSnapTuning {
  /** 高斯核带宽（px）：落在 2*spread 内的样本互相叠高。 */
  spread: number;
  /** 半衰期（按松手次数计，不按天数）：每过 halfLife 次拖拽旧样本权重减半。 */
  halfLife: number;
  /** 形成磁吸点的最小累积权重（约 3 次近期一致拖拽）。 */
  minWeight: number;
  /** 吸附半径（px）：指针进入 [point - snap, point + snap] 时吸附到偏好宽度。 */
  snap: number;
  /** 这么快之内的再次松手视为同一次微调，覆盖上一条样本。 */
  correctionMs: number;
  /** 最多保留的历史样本条数。 */
  keep: number;
  /** 在吸附区内停顿超过此时长（ms）自动解锁磁吸，进入 1:1 精细微调。 */
  dwellMs: number;
}

export const RAIL_SNAP_DEFAULTS: RailSnapTuning = {
  spread: 8,
  halfLife: 5,
  minWeight: 2.5,
  snap: 10,
  correctionMs: 2000,
  keep: 40,
  dwellMs: 320,
};

export function sampleWeights(samples: readonly RailSample[], halfLife: number): number[] {
  const n = samples.length;
  return samples.map((_, index) => 0.5 ** ((n - 1 - index) / halfLife));
}

export function sampleDensity(
  samples: readonly RailSample[],
  weights: readonly number[],
  widthPx: number,
  spread: number,
): number {
  let sum = 0;
  for (let index = 0; index < samples.length; index += 1) {
    const delta = widthPx - samples[index].widthPx;
    sum += weights[index] * Math.exp(-(delta * delta) / (2 * spread * spread));
  }
  return sum;
}

function sampleSupport(
  samples: readonly RailSample[],
  weights: readonly number[],
  widthPx: number,
  spread: number,
): number {
  return samples.reduce(
    (sum, sample, index) => (Math.abs(sample.widthPx - widthPx) <= 2 * spread ? sum + weights[index] : sum),
    0,
  );
}

function tallestPeak(samples: readonly RailSample[], tuning: RailSnapTuning): { widthPx: number; support: number } {
  const weights = sampleWeights(samples, tuning.halfLife);
  const from = Math.floor(Math.min(...samples.map((sample) => sample.widthPx)));
  const to = Math.ceil(Math.max(...samples.map((sample) => sample.widthPx)));
  let best = from;
  let top = -1;
  for (let x = from; x <= to; x += 1) {
    const d = sampleDensity(samples, weights, x, tuning.spread);
    if (d > top) {
      top = d;
      best = x;
    }
  }
  return { widthPx: best, support: sampleSupport(samples, weights, best, tuning.spread) };
}

/**
 * 计算用户习惯的磁吸点（px）：
 * 只有当最高峰 support >= minWeight 时才形成磁吸点；一旦形成，只要后续最高峰仍在当前吸附区内，
 * 磁吸点像素就保持不动（避免每次拖拽偏移 1px）。
 */
export function favouriteRailWidth(
  samples: readonly RailSample[],
  tuning: RailSnapTuning = RAIL_SNAP_DEFAULTS,
): { widthPx: number; support: number } | null {
  let current: { widthPx: number; support: number } | null = null;
  for (let n = 1; n <= samples.length; n += 1) {
    const seen = samples.slice(0, n);
    const peak = tallestPeak(seen, tuning);
    if (peak.support < tuning.minWeight) {
      current = null;
    } else if (current && Math.abs(peak.widthPx - current.widthPx) <= tuning.snap) {
      current = {
        widthPx: current.widthPx,
        support: sampleSupport(seen, sampleWeights(seen, tuning.halfLife), current.widthPx, tuning.spread),
      };
    } else {
      current = peak;
    }
  }
  return current;
}

export function recordRailSample(
  samples: readonly RailSample[],
  widthPx: number,
  at: number,
  tuning: RailSnapTuning = RAIL_SNAP_DEFAULTS,
): RailSample[] {
  const last = samples[samples.length - 1];
  const corrected = Boolean(last && at - last.at < tuning.correctionMs);
  const next = corrected
    ? [...samples.slice(0, -1), { widthPx, at }]
    : [...samples, { widthPx, at }];
  return next.slice(-tuning.keep);
}
