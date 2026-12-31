import subprocess
import sys
from pathlib import Path

CHECK = Path(__file__).resolve().parents[2] / "plugins/skills/bundled/frontend-perf/scripts/check_tts.py"


def check(log):
    return subprocess.run([sys.executable, str(CHECK)], input=log, text=True, capture_output=True, check=False)


def test_slow_synthesis_is_not_hidden_by_warm_samples():
    result = check(
        "INFO: id=a frames=78 eos=True wall_ms=3660.5 cancel=False stop_ms=0.0\n"
        "INFO: id=b frames=99 eos=True wall_ms=16481.4 cancel=False stop_ms=0.0\n"
        "INFO: id=c frames=56 eos=False wall_ms=8508.1 cancel=True stop_ms=12.5\n"
    )
    assert result.returncode == 1
    assert "audio_ms=7820 wall_ms=16481.4 realtime=0.474x" in result.stdout
    assert "checked=2 slow=1 incomplete=0 cancelled=1" in result.stdout


def test_realtime_boundary_and_incomplete_generation():
    assert check("frames=30 eos=True wall_ms=2300 cancel=False").returncode == 0
    assert check("frames=30 eos=True wall_ms=2301 cancel=False").returncode == 1
    assert check("frames=30 eos=False wall_ms=2000 cancel=False").returncode == 1


def test_missing_or_ineligible_samples_cannot_pass():
    assert check("startup complete").returncode == 2
    assert check("frames=40 eos=False wall_ms=4000 cancel=True").returncode == 2
    assert check("frames=5 eos=True wall_ms=400 cancel=False").returncode == 2
