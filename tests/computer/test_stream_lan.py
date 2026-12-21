from plugins.computer.stream import http_lan_address


def test_http_lan_address_requires_same_origin_private_ipv4() -> None:
    for ip in ("192.168.1.2", "10.0.0.1", "172.16.0.1", "172.31.255.254"):
        assert http_lan_address(f"http://{ip}:2236", f"{ip}:2236") == ip
    for host in ("example.org", "8.8.8.8", "172.32.0.1", "169.254.1.1", "127.0.0.1", "[::1]", "[bad"):
        assert http_lan_address(f"http://{host}", host) is None
    assert http_lan_address("http://10.0.0.1", "10.0.0.1:2236") is None
    assert http_lan_address("https://10.0.0.1", "10.0.0.1") is None
    assert http_lan_address("", "10.0.0.1") is None


def test_lan_session_uses_shell_host() -> None:
    from unittest.mock import AsyncMock, Mock, patch

    from fastapi import FastAPI
    from fastapi.testclient import TestClient

    from plugins.computer import dashboard
    from plugins.computer.stream import StreamConfig, StreamSettings

    app = FastAPI()
    context = Mock()
    context.workload_url.return_value = "http://localhost"
    context.require.return_value = StreamSettings(StreamConfig(), AsyncMock())
    path = "/api/dashboard/computer/stream-session?prefer=lan"
    headers = {"origin": "http://192.168.1.2:2236", "x-akashic-host": "192.168.1.2:2236"}
    with patch.object(dashboard, "StreamAccess", return_value=AsyncMock()), dashboard.register(app, context), TestClient(app) as client:
        assert client.post(path, headers=headers).json() == {"mode": "webrtc", "rtcConfig": {"iceServers": []}}
        headers["host"] = "192.168.1.2:2236"
        headers["x-akashic-host"] = "192.168.1.3:2236"
        assert client.post(path, headers=headers).status_code == 409
