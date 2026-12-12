from plugins.ui.contract import UI
api_version = 3
name = "conversation-ui"
version = "1.0.0"

inject = (UI,)


async def apply(ctx):
    registry = ctx.require(UI)
    # COMPAT_V3_BRIDGE 旧宿主无法解析分块的相对导入。UI 换代会重新进入 apply。
    web = "web_module.js" if hasattr(registry, "host_protocol_version") else "web_module_v3.js"
    await registry.register(
        ctx, web=web,
        requires=("shell.pages.v1",),
        provides=("conversation.tools.v2",),
        contract_digests={
            "conversation.tools.v2": "b3f5e9aea07351d69ab1ae55d2dcf18c5e352fc61b6354d4af34dbeca16787eb",
        },
    )
