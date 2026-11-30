"""微信 iLink CDN 媒体 AES-128-ECB 加解密与下载上传工具。

1:1 转译自 Memoh weixin/crypto.go（源自 @tencent-weixin/openclaw-weixin，MIT）。
采用零外部依赖的纯 Python FIPS-197 AES-128-ECB 实现，避免引入额外 C 扩展依赖。
"""

from __future__ import annotations

import asyncio
import base64
from urllib.parse import quote, urlsplit

import aiohttp

# FIPS-197 AES S-Box 与逆 S-Box
_SBOX: tuple[int, ...] = (
    0x63, 0x7C, 0x77, 0x7B, 0xF2, 0x6B, 0x6F, 0xC5, 0x30, 0x01, 0x67, 0x2B, 0xFE, 0xD7, 0xAB, 0x76,
    0xCA, 0x82, 0xC9, 0x7D, 0xFA, 0x59, 0x47, 0xF0, 0xAD, 0xD4, 0xA2, 0xAF, 0x9C, 0xA4, 0x72, 0xC0,
    0xB7, 0xFD, 0x93, 0x26, 0x36, 0x3F, 0xF7, 0xCC, 0x34, 0xA5, 0xE5, 0xF1, 0x71, 0xD8, 0x31, 0x15,
    0x04, 0xC7, 0x23, 0xC3, 0x18, 0x96, 0x05, 0x9A, 0x07, 0x12, 0x80, 0xE2, 0xEB, 0x27, 0xB2, 0x75,
    0x09, 0x83, 0x2C, 0x1A, 0x1B, 0x6E, 0x5A, 0xA0, 0x52, 0x3B, 0xD6, 0xB3, 0x29, 0xE3, 0x2F, 0x84,
    0x53, 0xD1, 0x00, 0xED, 0x20, 0xFC, 0xB1, 0x5B, 0x6A, 0xCB, 0xBE, 0x39, 0x4A, 0x4C, 0x58, 0xCF,
    0xD0, 0xEF, 0xAA, 0xFB, 0x43, 0x4D, 0x33, 0x85, 0x45, 0xF9, 0x02, 0x7F, 0x50, 0x3C, 0x9F, 0xA8,
    0x51, 0xA3, 0x40, 0x8F, 0x92, 0x9D, 0x38, 0xF5, 0xBC, 0xB6, 0xDA, 0x21, 0x10, 0xFF, 0xF3, 0xD2,
    0xCD, 0x0C, 0x13, 0xEC, 0x5F, 0x97, 0x44, 0x17, 0xC4, 0xA7, 0x7E, 0x3D, 0x64, 0x5D, 0x19, 0x73,
    0x60, 0x81, 0x4F, 0xDC, 0x22, 0x2A, 0x90, 0x88, 0x46, 0xEE, 0xB8, 0x14, 0xDE, 0x5E, 0x0B, 0xDB,
    0xE0, 0x32, 0x3A, 0x0A, 0x49, 0x06, 0x24, 0x5C, 0xC2, 0xD3, 0xAC, 0x62, 0x91, 0x95, 0xE4, 0x79,
    0xE7, 0xC8, 0x37, 0x6D, 0x8D, 0xD5, 0x4E, 0xA9, 0x6C, 0x56, 0xF4, 0xEA, 0x65, 0x7A, 0xAE, 0x08,
    0xBA, 0x78, 0x25, 0x2E, 0x1C, 0xA6, 0xB4, 0xC6, 0xE8, 0xDD, 0x74, 0x1F, 0x4B, 0xBD, 0x8B, 0x8A,
    0x70, 0x3E, 0xB5, 0x66, 0x48, 0x03, 0xF6, 0x0E, 0x61, 0x35, 0x57, 0xB9, 0x86, 0xC1, 0x1D, 0x9E,
    0xE1, 0xF8, 0x98, 0x11, 0x69, 0xD9, 0x8E, 0x94, 0x9B, 0x1E, 0x87, 0xE9, 0xCE, 0x55, 0x28, 0xDF,
    0x8C, 0xA1, 0x89, 0x0D, 0xBF, 0xE6, 0x42, 0x68, 0x41, 0x99, 0x2D, 0x0F, 0xB0, 0x54, 0xBB, 0x16,
)

_INV_SBOX: tuple[int, ...] = tuple(
    next(i for i, v in enumerate(_SBOX) if v == target) for target in range(256)
)

_RCON: tuple[int, ...] = (0x00, 0x01, 0x02, 0x04, 0x08, 0x10, 0x20, 0x40, 0x80, 0x1B, 0x36)


def _xtime(a: int) -> int:
    return ((a << 1) ^ 0x1B) & 0xFF if a & 0x80 else (a << 1) & 0xFF


def _gmul(a: int, b: int) -> int:
    p = 0
    for _ in range(8):
        if b & 1:
            p ^= a
        a = _xtime(a)
        b >>= 1
    return p


_MUL2: tuple[int, ...] = tuple(_xtime(i) for i in range(256))
_MUL3: tuple[int, ...] = tuple(_gmul(i, 3) for i in range(256))
_MUL9: tuple[int, ...] = tuple(_gmul(i, 9) for i in range(256))
_MUL11: tuple[int, ...] = tuple(_gmul(i, 11) for i in range(256))
_MUL13: tuple[int, ...] = tuple(_gmul(i, 13) for i in range(256))
_MUL14: tuple[int, ...] = tuple(_gmul(i, 14) for i in range(256))


def _expand_key_128(key: bytes) -> list[list[int]]:
    if len(key) != 16:
        raise ValueError(f"AES-128 密钥长度必须为 16 字节，收到 {len(key)}")
    w: list[list[int]] = [list(key[i : i + 4]) for i in range(0, 16, 4)]
    for i in range(4, 44):
        temp = list(w[i - 1])
        if i % 4 == 0:
            temp = [_SBOX[temp[1]] ^ _RCON[i // 4], _SBOX[temp[2]], _SBOX[temp[3]], _SBOX[temp[0]]]
        w.append([w[i - 4][j] ^ temp[j] for j in range(4)])
    return [w[r * 4] + w[r * 4 + 1] + w[r * 4 + 2] + w[r * 4 + 3] for r in range(11)]


def _encrypt_block(block: bytes, round_keys: list[list[int]]) -> bytes:
    rk0 = round_keys[0]
    s = [block[i] ^ rk0[i] for i in range(16)]
    for r in range(1, 10):
        # SubBytes + ShiftRows
        t = (
            _SBOX[s[0]], _SBOX[s[5]], _SBOX[s[10]], _SBOX[s[15]],
            _SBOX[s[4]], _SBOX[s[9]], _SBOX[s[14]], _SBOX[s[3]],
            _SBOX[s[8]], _SBOX[s[13]], _SBOX[s[2]], _SBOX[s[7]],
            _SBOX[s[12]], _SBOX[s[1]], _SBOX[s[6]], _SBOX[s[11]],
        )
        rk = round_keys[r]
        # MixColumns + AddRoundKey
        out = [0] * 16
        for c in range(0, 16, 4):
            a0, a1, a2, a3 = t[c], t[c + 1], t[c + 2], t[c + 3]
            out[c] = _MUL2[a0] ^ _MUL3[a1] ^ a2 ^ a3 ^ rk[c]
            out[c + 1] = a0 ^ _MUL2[a1] ^ _MUL3[a2] ^ a3 ^ rk[c + 1]
            out[c + 2] = a0 ^ a1 ^ _MUL2[a2] ^ _MUL3[a3] ^ rk[c + 2]
            out[c + 3] = _MUL3[a0] ^ a1 ^ a2 ^ _MUL2[a3] ^ rk[c + 3]
        s = out
    rk10 = round_keys[10]
    return bytes((
        _SBOX[s[0]] ^ rk10[0], _SBOX[s[5]] ^ rk10[1], _SBOX[s[10]] ^ rk10[2], _SBOX[s[15]] ^ rk10[3],
        _SBOX[s[4]] ^ rk10[4], _SBOX[s[9]] ^ rk10[5], _SBOX[s[14]] ^ rk10[6], _SBOX[s[3]] ^ rk10[7],
        _SBOX[s[8]] ^ rk10[8], _SBOX[s[13]] ^ rk10[9], _SBOX[s[2]] ^ rk10[10], _SBOX[s[7]] ^ rk10[11],
        _SBOX[s[12]] ^ rk10[12], _SBOX[s[1]] ^ rk10[13], _SBOX[s[6]] ^ rk10[14], _SBOX[s[11]] ^ rk10[15],
    ))


def _decrypt_block(block: bytes, round_keys: list[list[int]]) -> bytes:
    rk10 = round_keys[10]
    s = [block[i] ^ rk10[i] for i in range(16)]
    for r in range(9, 0, -1):
        # InvShiftRows + InvSubBytes
        t = (
            _INV_SBOX[s[0]], _INV_SBOX[s[13]], _INV_SBOX[s[10]], _INV_SBOX[s[7]],
            _INV_SBOX[s[4]], _INV_SBOX[s[1]], _INV_SBOX[s[14]], _INV_SBOX[s[11]],
            _INV_SBOX[s[8]], _INV_SBOX[s[5]], _INV_SBOX[s[2]], _INV_SBOX[s[15]],
            _INV_SBOX[s[12]], _INV_SBOX[s[9]], _INV_SBOX[s[6]], _INV_SBOX[s[3]],
        )
        rk = round_keys[r]
        # AddRoundKey + InvMixColumns
        out = [0] * 16
        for c in range(0, 16, 4):
            a0 = t[c] ^ rk[c]
            a1 = t[c + 1] ^ rk[c + 1]
            a2 = t[c + 2] ^ rk[c + 2]
            a3 = t[c + 3] ^ rk[c + 3]
            out[c] = _MUL14[a0] ^ _MUL11[a1] ^ _MUL13[a2] ^ _MUL9[a3]
            out[c + 1] = _MUL9[a0] ^ _MUL14[a1] ^ _MUL11[a2] ^ _MUL13[a3]
            out[c + 2] = _MUL13[a0] ^ _MUL9[a1] ^ _MUL14[a2] ^ _MUL11[a3]
            out[c + 3] = _MUL11[a0] ^ _MUL13[a1] ^ _MUL9[a2] ^ _MUL14[a3]
        s = out
    rk0 = round_keys[0]
    return bytes((
        _INV_SBOX[s[0]] ^ rk0[0], _INV_SBOX[s[13]] ^ rk0[1], _INV_SBOX[s[10]] ^ rk0[2], _INV_SBOX[s[7]] ^ rk0[3],
        _INV_SBOX[s[4]] ^ rk0[4], _INV_SBOX[s[1]] ^ rk0[5], _INV_SBOX[s[14]] ^ rk0[6], _INV_SBOX[s[11]] ^ rk0[7],
        _INV_SBOX[s[8]] ^ rk0[8], _INV_SBOX[s[5]] ^ rk0[9], _INV_SBOX[s[2]] ^ rk0[10], _INV_SBOX[s[15]] ^ rk0[11],
        _INV_SBOX[s[12]] ^ rk0[12], _INV_SBOX[s[9]] ^ rk0[13], _INV_SBOX[s[6]] ^ rk0[14], _INV_SBOX[s[3]] ^ rk0[15],
    ))


def pkcs7_pad(data: bytes, block_size: int = 16) -> bytes:
    padding = block_size - (len(data) % block_size)
    return data + bytes([padding] * padding)


def pkcs7_unpad(data: bytes, block_size: int = 16) -> bytes:
    if not data:
        return data
    padding = data[-1]
    if padding == 0 or padding > block_size or padding > len(data):
        raise ValueError(f"无效的 PKCS7 padding: {padding}")
    if any(b != padding for b in data[-padding:]):
        raise ValueError("无效的 PKCS7 padding 字节")
    return data[:-padding]


def encrypt_aes_ecb(plaintext: bytes, key: bytes) -> bytes:
    """使用 AES-128-ECB + PKCS7 加密。"""
    round_keys = _expand_key_128(key)
    padded = pkcs7_pad(plaintext, 16)
    return b"".join(_encrypt_block(padded[i : i + 16], round_keys) for i in range(0, len(padded), 16))


def decrypt_aes_ecb(ciphertext: bytes, key: bytes) -> bytes:
    """使用 AES-128-ECB + PKCS7 解密。"""
    if len(ciphertext) % 16 != 0:
        raise ValueError(f"密文长度 {len(ciphertext)} 不是 16 字节的整数倍")
    round_keys = _expand_key_128(key)
    plain = b"".join(_decrypt_block(ciphertext[i : i + 16], round_keys) for i in range(0, len(ciphertext), 16))
    return pkcs7_unpad(plain, 16)


def aes_ecb_padded_size(plaintext_size: int) -> int:
    """计算 AES-128-ECB PKCS7 填充后的密文长度。"""
    return ((plaintext_size + 1 + 15) // 16) * 16


def parse_aes_key(aes_key_b64: str) -> bytes:
    """解析 iLink 媒体 AES 密钥：兼容 base64(16B raw) 与 base64(32-char hex)。"""
    decoded = base64.b64decode(aes_key_b64.strip())
    if len(decoded) == 16:
        return decoded
    if len(decoded) == 32:
        text = decoded.decode("ascii", errors="strict")
        if all(c in "0123456789abcdefABCDEF" for c in text):
            return bytes.fromhex(text)
    raise ValueError(f"AES 密钥长度无效: {len(decoded)}")


def encode_aes_key_for_send(key: bytes) -> str:
    """发送媒体时按 iLink 线协议编码：base64(hex(raw_key))。"""
    return base64.b64encode(key.hex().encode("ascii")).decode("ascii")


def _is_localhost(host: str) -> bool:
    lowered = host.lower().strip()
    return lowered in {"localhost", "127.0.0.1", "::1"}


def resolve_cdn_url(full_url: str, fallback_url: str, *, allow_localhost_http: bool = False) -> str:
    """优先采用服务端返回的 full_url，否则使用拼装地址；拒绝非安全协议。"""
    cleaned = full_url.strip()
    if not cleaned:
        return fallback_url
    parsed = urlsplit(cleaned)
    if parsed.scheme == "https" and parsed.hostname:
        return cleaned
    if allow_localhost_http and parsed.scheme == "http" and parsed.hostname and _is_localhost(parsed.hostname):
        return cleaned
    raise ValueError(f"拒绝非 HTTPS 的微信 CDN 地址: {cleaned}")


def build_cdn_download_url(encrypted_query_param: str, cdn_base_url: str) -> str:
    return f"{cdn_base_url.rstrip('/')}/download?encrypted_query_param={quote(encrypted_query_param, safe='')}"


def build_cdn_upload_url(cdn_base_url: str, upload_param: str, filekey: str) -> str:
    return (
        f"{cdn_base_url.rstrip('/')}/upload?encrypted_query_param={quote(upload_param, safe='')}"
        f"&filekey={quote(filekey, safe='')}"
    )


async def _read_bounded(resp: aiohttp.ClientResponse, max_bytes: int) -> bytes:
    """按块读取响应并实时执行大小上限，避免超大响应耗尽内存。"""
    buf = bytearray()
    async for chunk in resp.content.iter_chunked(65536):
        buf.extend(chunk)
        if len(buf) > max_bytes:
            raise ValueError(f"微信附件超过大小上限 ({max_bytes} 字节)")
    return bytes(buf)


async def download_cdn_bytes(
    session: aiohttp.ClientSession,
    *,
    cdn_base_url: str,
    encrypted_query_param: str,
    full_url: str = "",
    aes_key_b64: str = "",
    max_bytes: int = 50 * 1024 * 1024,
) -> bytes:
    """从微信 CDN 下载媒体并按需 AES-128-ECB 解密。"""
    allow_local = urlsplit(cdn_base_url).scheme == "http" and _is_localhost(urlsplit(cdn_base_url).hostname or "")
    target_url = resolve_cdn_url(
        full_url,
        build_cdn_download_url(encrypted_query_param, cdn_base_url),
        allow_localhost_http=allow_local,
    )
    async with session.get(target_url, allow_redirects=False) as resp:
        if resp.status != 200:
            raise RuntimeError(f"微信 CDN 下载失败: HTTP {resp.status}")
        raw = await _read_bounded(resp, max_bytes)
    if aes_key_b64.strip():
        key = parse_aes_key(aes_key_b64)
        return await asyncio.to_thread(decrypt_aes_ecb, raw, key)
    return raw


async def upload_cdn_bytes(
    session: aiohttp.ClientSession,
    *,
    cdn_base_url: str,
    upload_param: str,
    upload_full_url: str,
    filekey: str,
    plaintext: bytes,
    aes_key: bytes,
) -> str:
    """AES-128-ECB 加密并上传到微信 CDN，返回响应头中的 x-encrypted-param。"""
    ciphertext = await asyncio.to_thread(encrypt_aes_ecb, plaintext, aes_key)
    allow_local = urlsplit(cdn_base_url).scheme == "http" and _is_localhost(urlsplit(cdn_base_url).hostname or "")
    target_url = resolve_cdn_url(
        upload_full_url,
        build_cdn_upload_url(cdn_base_url, upload_param, filekey),
        allow_localhost_http=allow_local,
    )
    async with session.post(
        target_url,
        data=ciphertext,
        headers={"Content-Type": "application/octet-stream"},
        allow_redirects=False,
    ) as resp:
        if resp.status != 200:
            raise RuntimeError(f"微信 CDN 上传失败: HTTP {resp.status}")
        download_param = resp.headers.get("x-encrypted-param", "").strip()
    if not download_param:
        raise RuntimeError("微信 CDN 上传响应缺少 x-encrypted-param 头")
    return download_param
