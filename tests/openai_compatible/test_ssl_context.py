"""HTTPX 默认信任库、环境覆盖和文件替换。"""
from __future__ import annotations

from contextlib import aclosing
import os
from pathlib import Path
import ssl

import httpx
import pytest

from plugins.openai_compatible import driver


@pytest.mark.asyncio
async def test_clients_share_only_the_current_trust_settings(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    """使用真实 HTTPX 工厂，检查 CA 源、验证标志与缓存失效。"""
    monkeypatch.delenv("SSL_CERT_FILE", raising=False)
    monkeypatch.delenv("SSL_CERT_DIR", raising=False)
    driver._default_ssl_context.cache_clear()
    config = driver._ConnectionConfig("https://localhost", 1, 1, 0, False)
    create = httpx.create_ssl_context
    contexts: list[ssl.SSLContext] = []

    def observe() -> ssl.SSLContext:
        context = create()
        contexts.append(context)
        return context

    monkeypatch.setattr(httpx, "create_ssl_context", observe)

    async def client():
        async with aclosing(driver._client(config)):
            pass

    try:
        await client()
        await client()
        assert len(contexts) == 1
        roots = contexts[0].get_ca_certs(binary_form=True)
        assert roots == create().get_ca_certs(binary_form=True)
        monkeypatch.setenv("SSL_CERT_DIR", str(tmp_path))
        await client()
        assert contexts[-1].get_ca_certs() == []
        bundle = tmp_path / "ca.pem"
        bundle.write_text(ssl.DER_cert_to_PEM_cert(roots[0]))
        os.utime(bundle, (1, 1))
        monkeypatch.setenv("SSL_CERT_FILE", str(bundle))
        await client()
        await client()
        assert len(contexts) == 3
        assert contexts[-1].get_ca_certs(binary_form=True) == [roots[0]]
        assert all(ctx.check_hostname and ctx.verify_mode == ssl.CERT_REQUIRED for ctx in contexts)
        bundle.write_text("invalid")
        with pytest.raises(ssl.SSLError):
            await client()
    finally:
        driver._default_ssl_context.cache_clear()
