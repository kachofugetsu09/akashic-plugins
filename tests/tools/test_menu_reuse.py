from contextlib import asynccontextmanager, closing
from types import SimpleNamespace

import pytest

from agent.plugin_composition import CompositionRoot, PluginRuntime
from agent.plugin_composition.tasks import TASKS, PluginTasks
from plugins.delivery.senders import DELIVERY_SENDERS, Senders
from plugins.ledger.bindings import Bindings
from plugins.ledger.contract import BINDINGS, OWNER_STATE
from plugins.ledger.log import MessageLog
from plugins.ledger.services import OwnerState
from plugins.subagent import plugin as subagent
from plugins.tool_search import plugin as search
from plugins.tools.contract import ALL_TOOLS, TOOL_LOADING_PRESENTATION, TOOLS
from plugins.tools.menu import NativePresentation
from plugins.tools.plugin import ToolCatalog
from plugins.tools.program import ToolProgramFactory


@pytest.fixture
async def menus(tmp_path):
    """Build real menus against one ledger and replaceable contributors."""
    root = CompositionRoot("menus")
    tasks = PluginTasks()
    factories = []
    state = {"choice": "a"}
    descriptions = {"other": "other"}

    @asynccontextmanager
    async def unopened(*args):
        raise AssertionError("Menu creation must not open a tool")
        yield

    async def tools(ctx):
        catalog = ToolCatalog(ctx, ctx.require(TASKS).open(ctx))
        await ctx.provide(TOOLS, catalog)
        await ctx.provide(ALL_TOOLS, catalog._all_view)
        factories.append(ToolProgramFactory(ctx, catalog))

    async def delivery(ctx):
        await ctx.provide(DELIVERY_SENDERS, Senders(ctx))

    async def capture(options):
        return {**state, **options}

    async def register(ctx):
        catalog = ctx.require(TOOLS)
        for name in ("plain", "other", "dynamic"):
            await catalog.register(
                ctx, name=name, description=descriptions.get(name, name),
                parameters={"type": "object"}, open=unopened,
                capture=capture if name == "dynamic" else None,
            )

    async def mount(apply, name, inject, version="1"):
        runtime = PluginRuntime(name, name + version, tmp_path, tmp_path / name, tmp_path, {})
        return await root.mount(apply, name=name, runtime=runtime, inject=inject)

    async def authorize(*args):
        return {"decision": "allowed"}

    async def create(view, presentation=None):
        return await factories[0].create_menu(
            log.reader("s"), "chat", content={}, check_start=lambda tx: None,
            authorize=authorize, view=view, presentation=presentation,
        )

    with closing(MessageLog(tmp_path / "sessions.db")) as log:
        try:
            bindings = Bindings(log, root.context)
            await root.context.provide(TASKS, tasks)
            await root.context.provide(BINDINGS, bindings)
            await root.context.provide(OWNER_STATE, OwnerState(log))
            await mount(tools, "tools", (TASKS, BINDINGS, OWNER_STATE))
            owner = await mount(register, "examples", (TOOLS,))
            await mount(delivery, "delivery", ())
            await mount(subagent.apply, "subagent", (TOOLS, ALL_TOOLS, BINDINGS, DELIVERY_SENDERS, OWNER_STATE))
            await mount(search.apply, "tool_search", search.inject)
            yield SimpleNamespace(
                mount=mount, unopened=unopened, create=create, catalog=root.context.require(TOOLS), all=root.context.require(ALL_TOOLS),
                present=root.context.require(TOOL_LOADING_PRESENTATION), state=state, owner=owner, descriptions=descriptions,
                replace=lambda: mount(register, "examples", (TOOLS,), "2"),
                describe=lambda menu, name: bindings.describe(menu.bind(name), TOOLS),
            )
        finally:
            await tasks.close()
            await root.dispose()


async def test_menu_rechecks_spawn_state_and_generation(menus):
    view = menus.all()
    first = await menus.create(view)
    menus.state["choice"] = "b"
    second = await menus.create(view)
    assert all(a is b for a, b in zip(first.schemas, second.schemas, strict=True))
    assert first.bind("plain") == second.bind("plain")
    assert first.bind("dynamic") != second.bind("dynamic")
    for menu in (first, second):
        assert menus.describe(menu, "spawn")["state"]["tools"]["dynamic"] == menu.bind("dynamic")
    await menus.owner.dispose()
    menus.descriptions["other"] = "new"
    await menus.replace()
    with pytest.raises(RuntimeError, match="已经失效"):
        await menus.create(view)
    current = await menus.create(menus.all())
    assert first.bind("plain") != current.bind("plain")
    old = {s["function"]["name"]: s for s in first.schemas}
    new = {s["function"]["name"]: s for s in current.schemas}
    assert new["plain"] == old["plain"] and new["plain"] is not old["plain"]
    assert new["other"]["function"]["description"] == "new"
    assert old["other"]["function"]["description"] == "other"


async def test_menu_preserves_custom_configuration(menus):
    calls = []

    class Custom(NativePresentation):
        def configuration(self, name):
            calls.append(name)
            return {"choice": "custom"} if name == "dynamic" else None

    view = menus.catalog.view(menus.all().select("plain"), menus.all().select("dynamic"))
    custom = Custom({"plain": dict(view.select("plain").description, description="custom")})
    menu = await menus.create(view, custom)
    assert calls == ["plain", "dynamic"]
    assert menu.schemas is custom.schemas
    assert menus.describe(menu, "dynamic")["state"] == {"choice": "custom"}
    native = await menus.create(view)
    assert native.schemas[0]["function"]["description"] == "plain"
    assert menus.describe(native, "dynamic")["state"] == {"choice": "a"}


async def test_loader_tracks_expanded_and_hidden_grants(menus):
    plain = menus.all().select("plain")
    other = menus.all().select("other")
    previous = None
    for refs in ((plain,), (plain, other), (), (other,)):
        menu = await menus.create(*menus.present(menus.catalog.view(*refs)))
        assert menu.names == {"load_tools", *(ref.name for ref in refs)}
        assert [s["function"]["name"] for s in menu.schemas] == ["load_tools", "tool_call"]
        if previous is not None:
            assert menu.schemas[0] is previous.schemas[0]
            assert menu.bind("load_tools") != previous.bind("load_tools")
        previous = menu
        async with menus.catalog.open(menus.describe(menu, "load_tools")) as loader:
            result = await loader.invoke("load", {"plugin": "examples"})
            assert result.outcome == ("success" if refs else "error")
            for ref in (plain, other):
                assert (f'"name": "{ref.name}"' in result.parts[0].value) == (ref in refs)


async def test_try_schemas_bounds_cold_work_and_reuses_ready_schemas(menus):
    plain = menus.all().select("plain")
    view = menus.catalog.view(plain)
    native = await menus.create(view)
    assert native.try_schemas() is native.schemas
    with pytest.raises(TypeError):
        native.try_schemas()[0]["function"]["parameters"]["type"] = "changed"

    for descriptions in (
        {"plain": dict(plain.description)},
        {str(i): plain.description for i in range(80)},
    ):
        menu = await menus.create(view, NativePresentation(descriptions))
        assert menu.try_schemas() is None
        ready = menu.schemas
        assert menu.try_schemas() is ready

    loading = await menus.create(*menus.present(view))
    ready = loading.try_schemas()
    assert ready is loading.schemas
    next_menu = await menus.create(*menus.present(view))
    assert next_menu.try_schemas() is ready


async def test_try_schemas_skips_lazy_presentations_and_overrides(menus):
    plain = menus.all().select("plain")
    view = menus.catalog.view(plain)
    awarded, _ = menus.present(view)

    class Lazy:
        @property
        def schemas(self):
            raise AssertionError("The inline probe must not read custom schemas")

        def configuration(self, name):
            return None

    class LazyNative(Lazy, NativePresentation):
        pass

    class LazyLoader(search.ToolLoadingPresentation):
        @property
        def schemas(self):
            raise AssertionError("The inline probe must not read a loader override")

    for presentation in (Lazy(), LazyNative({"plain": plain.description})):
        menu = await menus.create(view, presentation)
        assert menu.try_schemas() is None
    loader = LazyLoader(menus.catalog, awarded, awarded.select("load_tools"))
    menu = await menus.create(awarded, loader)
    assert menu.try_schemas() is None


async def test_try_schemas_bounds_direct_loader_and_shares_large_parameters(menus):
    refs = []

    async def register(ctx):
        catalog = ctx.require(TOOLS)
        await catalog.declare_group(ctx, always_on=True)
        for index in range(20):
            parameters = {"type": "object"}
            if index == 0:
                parameters["description"] = "x" * 100_000
            refs.append(await catalog.register(
                ctx, name=f"direct_{index}", description="direct",
                parameters=parameters, open=menus.unopened,
            ))

    await menus.mount(register, "direct", (TOOLS,))
    small = await menus.create(*menus.present(menus.catalog.view(refs[0])))
    ready = small.try_schemas()
    assert ready is small.schemas
    assert len(ready) == 3
    assert ready[0]["function"]["parameters"] is refs[0].description["parameters"]
    large = await menus.create(*menus.present(menus.catalog.view(*refs)))
    assert large.try_schemas() is None
    schemas = large.schemas
    assert large.try_schemas() is schemas
