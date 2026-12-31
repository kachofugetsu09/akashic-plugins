"""Check sustained akashic-m5-balance synthesis speed from server log lines on stdin."""

import re
import sys

# engine.stream emits frames * HOP - LOOKAHEAD samples at 24 kHz.
# Artificial tail silence added by the HTTP endpoint is not speech.
FRAME_MS = 80
LOOKAHEAD_MS = 100
MIN_AUDIO_MS = 2000
RESULT = re.compile(
    r"\bframes=(\d+) eos=(True|False) wall_ms=(\d+(?:\.\d+)?) cancel=(True|False)\b"
)


def main() -> int:
    checked = slow = incomplete = cancelled = short = 0
    for line in sys.stdin:
        match = RESULT.search(line)
        if not match:
            continue
        frames, eos, wall, cancel = match.groups()
        if cancel == "True":
            cancelled += 1
            continue
        wall_ms = float(wall)
        audio_ms = int(frames) * FRAME_MS - LOOKAHEAD_MS
        if eos != "True" or wall_ms <= 0 or audio_ms <= 0:
            incomplete += 1
            continue
        # Very short phrases are dominated by fixed startup costs.
        if audio_ms < MIN_AUDIO_MS:
            short += 1
            continue
        checked += 1
        slow += wall_ms > audio_ms
        print(f"audio_ms={audio_ms} wall_ms={wall_ms:g} realtime={audio_ms / wall_ms:.3f}x")
    print(f"checked={checked} slow={slow} incomplete={incomplete} cancelled={cancelled} short={short}")
    if slow or incomplete:
        return 1
    return 0 if checked else 2


if __name__ == "__main__":
    sys.exit(main())
