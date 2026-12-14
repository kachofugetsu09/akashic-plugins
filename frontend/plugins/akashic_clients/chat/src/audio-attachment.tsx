import { Download, Loader2, Pause, Play } from "lucide-react";
import {
  useEffect,
  useMemo,
  useRef,
  useState,
  type KeyboardEvent as ReactKeyboardEvent,
  type PointerEvent as ReactPointerEvent,
  type ReactNode,
} from "react";

const BAR_COUNT = 44;
const MAX_WAVEFORM_BYTES = 12 * 1024 * 1024;
const MAX_WAVEFORM_CACHE_ENTRIES = 128;
const MAX_DECODE_CONCURRENCY = 2;
const PLAYBACK_RATES = [1, 1.25, 1.5, 2] as const;

// 全局单活媒体协调器：消息流里连续试听多段语音，或打开视频灯箱时，新起播的媒体自动暂停前一个。
let activeMedia: HTMLMediaElement | null = null;

export function claimActiveMedia(element: HTMLMediaElement): void {
  if (activeMedia && activeMedia !== element && !activeMedia.paused) {
    activeMedia.pause();
  }
  activeMedia = element;
}

export function releaseActiveMedia(element: HTMLMediaElement): void {
  if (activeMedia === element) activeMedia = null;
}

// 解码缓存（LRU 上限）与并发队列：同一音频地址只算一次波形，限制峰值解码并发。
const waveformCache = new Map<string, number[]>();
const waveformInflight = new Map<string, Promise<number[] | null>>();
let activeDecodes = 0;
const decodeWaiters: Array<() => void> = [];

function acquireDecodeSlot(): Promise<void> {
  if (activeDecodes < MAX_DECODE_CONCURRENCY) {
    activeDecodes += 1;
    return Promise.resolve();
  }
  return new Promise((resolve) => {
    decodeWaiters.push(() => {
      activeDecodes += 1;
      resolve();
    });
  });
}

function releaseDecodeSlot(): void {
  activeDecodes = Math.max(0, activeDecodes - 1);
  const next = decodeWaiters.shift();
  if (next) next();
}

function rememberWaveform(url: string, bars: number[]): void {
  if (waveformCache.has(url)) waveformCache.delete(url);
  waveformCache.set(url, bars);
  if (waveformCache.size > MAX_WAVEFORM_CACHE_ENTRIES) {
    const oldest = waveformCache.keys().next().value;
    if (oldest !== undefined) waveformCache.delete(oldest);
  }
}

function fallbackWaveform(seedKey: string): number[] {
  let hash = 2166136261;
  for (let i = 0; i < seedKey.length; i += 1) {
    hash ^= seedKey.charCodeAt(i);
    hash = Math.imul(hash, 16777619);
  }
  const bars: number[] = [];
  for (let i = 0; i < BAR_COUNT; i += 1) {
    hash ^= hash << 13;
    hash ^= hash >>> 17;
    hash ^= hash << 5;
    const t = i / (BAR_COUNT - 1);
    const envelope = 0.45 + 0.55 * Math.sin(t * Math.PI);
    const jitter = ((hash >>> 0) % 1000) / 1000;
    bars.push(Number((0.2 + envelope * (0.28 + jitter * 0.42)).toFixed(3)));
  }
  return bars;
}

async function decodeWaveform(url: string, signal: AbortSignal): Promise<number[] | null> {
  const cached = waveformCache.get(url);
  if (cached) return cached;
  let pending = waveformInflight.get(url);
  if (!pending) {
    pending = (async () => {
      const AudioCtx = window.AudioContext
        ?? (window as unknown as { webkitAudioContext?: typeof AudioContext }).webkitAudioContext;
      if (!AudioCtx) return null;
      await acquireDecodeSlot();
      try {
        if (signal.aborted) return null;
        const response = await fetch(url, { signal });
        if (!response.ok) return null;
        const contentLength = Number(response.headers.get("content-length") ?? "0");
        if (contentLength > MAX_WAVEFORM_BYTES) return null;
        const buffer = await response.arrayBuffer();
        if (signal.aborted || buffer.byteLength === 0 || buffer.byteLength > MAX_WAVEFORM_BYTES) return null;
        const context = new AudioCtx();
        try {
          const decoded = await context.decodeAudioData(buffer.slice(0));
          const channel = decoded.getChannelData(0);
          if (channel.length === 0) return null;
          const step = Math.max(1, Math.floor(channel.length / BAR_COUNT));
          const raw: number[] = [];
          let peak = 0;
          for (let i = 0; i < BAR_COUNT; i += 1) {
            const start = i * step;
            const end = Math.min(channel.length, start + step);
            let sumSq = 0;
            const stride = Math.max(1, Math.floor((end - start) / 256));
            let count = 0;
            for (let j = start; j < end; j += stride) {
              const sample = channel[j];
              sumSq += sample * sample;
              count += 1;
            }
            const rms = count > 0 ? Math.sqrt(sumSq / count) : 0;
            raw.push(rms);
            if (rms > peak) peak = rms;
          }
          const scale = peak > 0.001 ? peak : 1;
          const normalized = raw.map((value) => {
            const shaped = Math.pow(Math.min(1, value / scale), 0.72);
            return Number((0.16 + shaped * 0.84).toFixed(3));
          });
          rememberWaveform(url, normalized);
          return normalized;
        } finally {
          await context.close().catch(() => undefined);
        }
      } finally {
        releaseDecodeSlot();
      }
    })().catch(() => null).finally(() => {
      waveformInflight.delete(url);
    });
    waveformInflight.set(url, pending);
  }
  return pending;
}

export function formatMediaDuration(seconds: number): string {
  if (!Number.isFinite(seconds) || seconds < 0) return "0:00";
  const rounded = Math.floor(seconds);
  const hours = Math.floor(rounded / 3600);
  const minutes = Math.floor((rounded % 3600) / 60);
  const secs = rounded % 60;
  if (hours > 0) {
    return `${hours}:${String(minutes).padStart(2, "0")}:${String(secs).padStart(2, "0")}`;
  }
  return `${minutes}:${String(secs).padStart(2, "0")}`;
}

export interface AudioAttachmentCardProps {
  name: string;
  url: string;
  ext: string;
  sizeLabel?: string;
  sizeBytes?: number;
  pending?: boolean;
  fileNameNode: ReactNode;
}

export function AudioAttachmentCard({
  name,
  url,
  ext,
  sizeLabel,
  sizeBytes,
  pending = false,
  fileNameNode,
}: AudioAttachmentCardProps) {
  const cardRef = useRef<HTMLDivElement>(null);
  const audioRef = useRef<HTMLAudioElement>(null);
  const waveRef = useRef<HTMLDivElement>(null);
  const activePointerIdRef = useRef<number | null>(null);

  const [playing, setPlaying] = useState(false);
  const [loading, setLoading] = useState(false);
  const [brokenUrl, setBrokenUrl] = useState<string | null>(null);
  const [duration, setDuration] = useState<number>(0);
  const [currentTime, setCurrentTime] = useState<number>(0);
  const [rateIndex, setRateIndex] = useState(0);
  const [hoverRatio, setHoverRatio] = useState<number | null>(null);
  const [draggingRatio, setDraggingRatio] = useState<number | null>(null);
  const [decodedWave, setDecodedWave] = useState<{ url: string; bars: number[] } | null>(null);

  const broken = brokenUrl === url;
  const placeholderBars = useMemo(() => fallbackWaveform(`${name}|${url}`), [name, url]);
  const bars = decodedWave && decodedWave.url === url ? decodedWave.bars : placeholderBars;
  const waveReady = decodedWave !== null && decodedWave.url === url;

  const rate = PLAYBACK_RATES[rateIndex];
  const progress = draggingRatio !== null
    ? draggingRatio
    : duration > 0
      ? Math.min(1, Math.max(0, currentTime / duration))
      : 0;
  const displayTime = draggingRatio !== null && duration > 0 ? draggingRatio * duration : currentTime;

  // 进入视口后再懒解码真实波形，避免长会话一次把几十条语音全拉下来。
  useEffect(() => {
    if (pending || broken || !url || (sizeBytes !== undefined && sizeBytes > MAX_WAVEFORM_BYTES)) return;
    const cached = waveformCache.get(url);
    if (cached) {
      setDecodedWave({ url, bars: cached });
      return;
    }
    const host = cardRef.current;
    if (!host) return;
    const controller = new AbortController();
    let started = false;
    const startDecode = () => {
      if (started || controller.signal.aborted) return;
      started = true;
      void decodeWaveform(url, controller.signal).then((result) => {
        if (!controller.signal.aborted && result) setDecodedWave({ url, bars: result });
      });
    };
    if (typeof IntersectionObserver === "undefined") {
      startDecode();
      return () => { controller.abort(); };
    }
    const observer = new IntersectionObserver((entries) => {
      if (entries.some((entry) => entry.isIntersecting)) {
        observer.disconnect();
        startDecode();
      }
    }, { rootMargin: "200px" });
    observer.observe(host);
    return () => {
      controller.abort();
      observer.disconnect();
    };
  }, [url, pending, broken, sizeBytes]);

  // 卸载时显式暂停并释放全局活跃播放槽位。
  useEffect(() => {
    const audio = audioRef.current;
    return () => {
      if (audio) {
        audio.pause();
        releaseActiveMedia(audio);
      }
    };
  }, []);

  const togglePlay = async () => {
    const audio = audioRef.current;
    if (!audio || pending) return;
    if (!audio.paused) {
      audio.pause();
      return;
    }
    if (broken) {
      setBrokenUrl(null);
      audio.load();
    }
    claimActiveMedia(audio);
    audio.playbackRate = rate;
    setLoading(true);
    try {
      await audio.play();
    } catch {
      setLoading(false);
      releaseActiveMedia(audio);
    }
  };

  const cycleRate = () => {
    const nextIndex = (rateIndex + 1) % PLAYBACK_RATES.length;
    setRateIndex(nextIndex);
    if (audioRef.current) audioRef.current.playbackRate = PLAYBACK_RATES[nextIndex];
  };

  const ratioFromClientX = (clientX: number): number => {
    const box = waveRef.current?.getBoundingClientRect();
    if (!box || box.width <= 0) return 0;
    return Math.min(1, Math.max(0, (clientX - box.left) / box.width));
  };

  const seekToRatio = (ratio: number) => {
    const audio = audioRef.current;
    if (!audio || !Number.isFinite(audio.duration) || audio.duration <= 0) return;
    const next = ratio * audio.duration;
    audio.currentTime = next;
    setCurrentTime(next);
  };

  const clearScrub = () => {
    activePointerIdRef.current = null;
    setDraggingRatio(null);
  };

  const onWavePointerDown = (event: ReactPointerEvent<HTMLDivElement>) => {
    if (pending || broken || duration <= 0) return;
    if (!event.isPrimary) return;
    if (event.pointerType === "mouse" && event.button !== 0) return;
    activePointerIdRef.current = event.pointerId;
    event.currentTarget.setPointerCapture(event.pointerId);
    const ratio = ratioFromClientX(event.clientX);
    setDraggingRatio(ratio);
  };

  const onWavePointerMove = (event: ReactPointerEvent<HTMLDivElement>) => {
    if (!event.isPrimary) return;
    const ratio = ratioFromClientX(event.clientX);
    if (event.pointerType === "mouse") setHoverRatio(ratio);
    if (activePointerIdRef.current === event.pointerId) setDraggingRatio(ratio);
  };

  const onWavePointerUp = (event: ReactPointerEvent<HTMLDivElement>) => {
    if (activePointerIdRef.current !== event.pointerId) return;
    const ratio = ratioFromClientX(event.clientX);
    if (event.currentTarget.hasPointerCapture(event.pointerId)) {
      event.currentTarget.releasePointerCapture(event.pointerId);
    }
    clearScrub();
    seekToRatio(ratio);
  };

  const onWaveKeyDown = (event: ReactKeyboardEvent<HTMLDivElement>) => {
    if (pending || broken) return;
    if (event.key === " " || event.key === "Enter") {
      event.preventDefault();
      void togglePlay();
      return;
    }
    if (duration <= 0) return;
    if (event.key === "Home") {
      event.preventDefault();
      seekToRatio(0);
      return;
    }
    if (event.key === "End") {
      event.preventDefault();
      seekToRatio(1);
      return;
    }
    const step = duration <= 15 ? 1 : 5;
    const delta = event.key === "ArrowRight" || event.key === "ArrowUp"
      ? step
      : event.key === "ArrowLeft" || event.key === "ArrowDown"
        ? -step
        : 0;
    if (delta === 0) return;
    event.preventDefault();
    const next = Math.min(duration, Math.max(0, currentTime + delta));
    seekToRatio(next / duration);
  };

  const metaParts: string[] = [];
  if (ext) metaParts.push(ext.toUpperCase());
  if (sizeLabel) metaParts.push(sizeLabel);
  if (broken) metaParts.push("加载失败，点播放重试");

  const hoverTime = hoverRatio !== null && duration > 0 ? formatMediaDuration(hoverRatio * duration) : null;
  const hoverTipLeft = hoverRatio !== null ? Math.min(91, Math.max(9, hoverRatio * 100)) : 50;
  const sliderDisabled = pending || broken || duration <= 0;

  return (
    <div
      ref={cardRef}
      className="ak-audio-card"
      data-playing={playing ? "" : undefined}
      data-broken={broken ? "" : undefined}
      data-waveform={waveReady ? "decoded" : "placeholder"}
      aria-busy={pending || undefined}
    >
      <audio
        ref={audioRef}
        src={pending ? undefined : url}
        preload="metadata"
        onLoadedMetadata={(event) => {
          const d = event.currentTarget.duration;
          if (Number.isFinite(d) && d > 0) setDuration(d);
        }}
        onDurationChange={(event) => {
          const d = event.currentTarget.duration;
          if (Number.isFinite(d) && d > 0) setDuration(d);
        }}
        onTimeUpdate={(event) => setCurrentTime(event.currentTarget.currentTime)}
        onPlay={(event) => {
          claimActiveMedia(event.currentTarget);
          setPlaying(true);
          setLoading(false);
        }}
        onPlaying={() => {
          setPlaying(true);
          setLoading(false);
        }}
        onWaiting={() => setLoading(true)}
        onPause={(event) => {
          setPlaying(false);
          setLoading(false);
          releaseActiveMedia(event.currentTarget);
        }}
        onEnded={(event) => {
          setPlaying(false);
          setLoading(false);
          setCurrentTime(0);
          releaseActiveMedia(event.currentTarget);
        }}
        onError={(event) => {
          setBrokenUrl(url);
          setPlaying(false);
          setLoading(false);
          releaseActiveMedia(event.currentTarget);
        }}
      />

      <button
        type="button"
        className="ak-audio-card__play"
        disabled={pending}
        aria-label={playing ? `暂停 ${name}` : broken ? `重试播放 ${name}` : `播放 ${name}`}
        onClick={() => void togglePlay()}
      >
        {loading ? (
          <Loader2 size={16} className="ak-audio-card__spin" aria-hidden="true" />
        ) : playing ? (
          <Pause size={16} fill="currentColor" aria-hidden="true" />
        ) : (
          <Play size={16} fill="currentColor" className="ak-audio-card__play-glyph" aria-hidden="true" />
        )}
      </button>

      <div className="ak-audio-card__body">
        <div className="ak-audio-card__head">
          <span className="ak-audio-card__title" title={name}>{fileNameNode}</span>
          <div className="ak-audio-card__actions">
            {!broken ? (
              <button
                type="button"
                className="ak-audio-card__rate"
                disabled={pending}
                aria-label={`播放倍速 ${rate} 倍`}
                title="切换倍速"
                onClick={cycleRate}
              >
                {rate}×
              </button>
            ) : null}
            <a
              className="ak-audio-card__download"
              href={url}
              download={name}
              aria-label={`下载 ${name}`}
              title="下载"
            >
              <Download size={14} aria-hidden="true" />
            </a>
          </div>
        </div>

        <div
          ref={waveRef}
          className="ak-audio-card__wave"
          role="slider"
          tabIndex={sliderDisabled ? -1 : 0}
          aria-disabled={sliderDisabled || undefined}
          aria-label={`${name} 播放进度`}
          aria-valuemin={0}
          aria-valuemax={Math.round(duration)}
          aria-valuenow={Math.round(displayTime)}
          aria-valuetext={`${formatMediaDuration(displayTime)} / ${duration > 0 ? formatMediaDuration(duration) : "未知时长"}`}
          onPointerDown={onWavePointerDown}
          onPointerMove={onWavePointerMove}
          onPointerUp={onWavePointerUp}
          onPointerCancel={clearScrub}
          onLostPointerCapture={clearScrub}
          onPointerLeave={() => setHoverRatio(null)}
          onKeyDown={onWaveKeyDown}
        >
          <div className="ak-audio-card__bars" aria-hidden="true">
            {bars.map((height, index) => {
              const barPos = (index + 0.5) / bars.length;
              const played = progress > 0 && barPos <= progress;
              const previewed = hoverRatio !== null && !played && barPos <= hoverRatio;
              return (
                <span
                  key={index}
                  className="ak-audio-card__bar"
                  data-state={played ? "played" : previewed ? "hover" : "idle"}
                  style={{ transform: `scaleY(${height})` }}
                />
              );
            })}
          </div>
          {hoverRatio !== null && duration > 0 ? (
            <>
              <span className="ak-audio-card__cursor" style={{ left: `${hoverRatio * 100}%` }} aria-hidden="true" />
              {hoverTime ? (
                <span className="ak-audio-card__cursor-tip" style={{ left: `${hoverTipLeft}%` }} aria-hidden="true">
                  {hoverTime}
                </span>
              ) : null}
            </>
          ) : null}
        </div>

        <div className="ak-audio-card__foot">
          <span className="ak-audio-card__time">
            {formatMediaDuration(displayTime)}
            <span className="ak-audio-card__sep" aria-hidden="true">/</span>
            {duration > 0 ? formatMediaDuration(duration) : "--:--"}
          </span>
          {metaParts.length ? <span className="ak-audio-card__meta">{metaParts.join(" · ")}</span> : null}
        </div>
      </div>

      {pending ? <span className="ak-attachment__skeleton" aria-hidden="true" /> : null}
    </div>
  );
}
