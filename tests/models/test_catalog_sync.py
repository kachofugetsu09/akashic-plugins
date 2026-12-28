"""手工行与目录行的字段归属互不影响。"""
from contextlib import closing

from plugins.models.contract import CapabilitySources, DiscoveredModel, ModelCapabilities
from plugins.models.settings import AddConnection, AddModel
from plugins.models.store import ModelsStore


def test_sync_keeps_manual_model_and_merges_mixed_sources(tmp_path):
    with closing(ModelsStore(tmp_path / "models.db", tmp_path / "backup")) as store:
        store.initialize()
        revision = store.add_connection(AddConnection(
            0, "c", "local", "openai-compatible", "http://localhost", "a", {"api_key": "placeholder"},
        ))
        for name in ("manual", "picked"):
            revision = store.add_model(AddModel(
                revision, name, "c", "chat", name,
                ModelCapabilities(8192, None, ("text", "image"), supported_reasoning_efforts=("high",)),
                CapabilitySources("models.dev-remote@old", "user", "provider", reasoning_efforts="user"),
                discovery_owned=name == "picked",
            ))
        before = store.read_snapshot()
        discovered = tuple(DiscoveredModel(
            None, name,
            ModelCapabilities(4096, 1024, supported_reasoning_efforts=("low",)),
            CapabilitySources("provider", "provider", reasoning_efforts="provider"),
        ) for name in ("manual", "picked"))
        assert store.sync_models(revision, "c", discovered) == revision + 1
        after = store.read_snapshot()
        assert after.models["manual"] == before.models["manual"]
        picked = after.models["picked"]
        assert picked.capabilities == ModelCapabilities(4096, None, ("text", "image"),
                                                        supported_reasoning_efforts=("high",))
        assert picked.capability_sources == CapabilitySources("provider", "user", "provider", reasoning_efforts="user")
        assert store.sync_models(after.revision, "c", discovered) == after.revision
