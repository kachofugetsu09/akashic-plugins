from plugins.computer.stream import http_lan_address


def test_http_lan_address_requires_same_origin_private_ipv4() -> None:
    for ip in ("192.168.1.2", "10.0.0.1", "172.16.0.1", "172.31.255.254"):
        assert http_lan_address(f"http://{ip}:2236", f"{ip}:2236") == ip
    for host in ("example.org", "8.8.8.8", "172.32.0.1", "169.254.1.1", "127.0.0.1", "[::1]", "[bad"):
        assert http_lan_address(f"http://{host}", host) is None
    assert http_lan_address("http://10.0.0.1", "10.0.0.1:2236") is None
    assert http_lan_address("https://10.0.0.1", "10.0.0.1") is None
    assert http_lan_address("", "10.0.0.1") is None
