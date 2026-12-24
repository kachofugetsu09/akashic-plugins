"""Verify import boundaries in a process untouched by pytest collection."""
import asyncio
from pathlib import Path
import shutil
import subprocess
import sys


def test_cold_start_and_first_diffusion(tmp_path: Path) -> None:
    subprocess.run([sys.executable, "-m", "tests.akasha.test_cold_start", str(tmp_path)], check=True)


def install(sources: Path) -> None:
    """Only the external embedding provider is unavailable."""
    from agent.plugin_composition.config_input import save_config

    shutil.copytree(Path(__file__).parents[2] / "plugins/akasha", sources / "akasha",
                    ignore=shutil.ignore_patterns("__pycache__"))
    save_config(sources.parent / "workspace/plugin-data/akasha-builtin", {"enabled": True})
    with (sources / "test_provider/plugin.py").open("a") as stream:
        stream.write("""
base_apply = apply
async def apply(ctx):
    from plugins.models.contract import EMBEDDINGS, ModelUnavailableError
    await base_apply(ctx)
    class Unconfigured:
        def describe(self):
            raise ModelUnavailableError("embedding not configured").exception()
    await ctx.provide(EMBEDDINGS, Unconfigured())
""")


async def check_start(path: Path) -> None:
    """Mount the real plugin and check its unavailable reminder before loading any graph."""
    from plugins.akasha import plugin

    assert plugin.name == "akasha"
    assert "numba" not in sys.modules and "numpy" not in sys.modules
    from plugins.context.contract import MATERIALS_V4
    from tests.test_default_reply import application

    async with application(path, replying=False, extra_sources=install) as (_, host):
        async with host.live_root.context.open_service(MATERIALS_V4) as service, service.bind() as view:
            result = await view.prepare((), "conversation")
            assert "embedding not configured" in str(result)
            assert "numba" not in sys.modules and "numpy" not in sys.modules


def check_diffusion() -> None:
    """Compare the first compiled push with the path-recording interpreter."""
    from plugins.akasha.domain.diffusion import residual_push
    from plugins.akasha.domain.graph import DynamicMemoryGraph, TEMPORAL_FORWARD
    from plugins.akasha.domain.model import MemoryConfig

    graph = DynamicMemoryGraph(3, MemoryConfig())
    for source, target in ((0, 1), (0, 2), (1, 0)):
        graph._add_edge(source=source, target=target, kind=TEMPORAL_FORWARD, bidirectional=False,
                        event=0, initial_weight=0.5, observed_credit=1.0, recurrent_credit=0.0)
    seed = ((0, 0.75), (1, 0.25))
    reference = residual_push(graph, seed, 0, restart=0.25, tolerance=1e-7, capture_paths=True)
    assert "numba" not in sys.modules
    actual = residual_push(graph, seed, 0, restart=0.25, tolerance=1e-7, capture_paths=False)
    assert "numba" in sys.modules
    assert actual.reserve.tobytes() == reference.reserve.tobytes()
    assert actual.active_nodes.tobytes() == reference.active_nodes.tobytes()
    assert (actual.pushes, actual.residual_l1) == (reference.pushes, reference.residual_l1)


if __name__ == "__main__":
    asyncio.run(check_start(Path(sys.argv[1])))
    check_diffusion()
