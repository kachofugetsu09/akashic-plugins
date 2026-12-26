import tomllib

from plugins.herdr.adapters import build_launch_args


def test_codex_passes_only_pane_identity_to_the_managed_stdio_bridge() -> None:
    script = '/opt/test "Herdr"/mcp-server.py'
    args = build_launch_args("codex", mcp_script_path=script)
    config = tomllib.loads("\n".join(args[i + 1] for i, arg in enumerate(args) if arg == "-c"))
    bridge = config["mcp_servers"]["akashic"]
    assert bridge["args"] == [script]
    assert set(bridge["env_vars"]) == {"HERDR_PANE_ID", "HC_TERMINAL_ID", "AKASHIC_HERDR_PANE_ID"}
    assert "env" not in bridge
    assert not any("mcp_servers" in arg for arg in build_launch_args("codex"))
