"""Настройки и общий HTTP-клиент."""
from __future__ import annotations

import os
import ssl
from pathlib import Path

import certifi
import httpx
from dotenv import load_dotenv

ROOT = Path(__file__).resolve().parent.parent
load_dotenv(ROOT / ".env")

TINVEST_TOKEN = os.getenv("TINVEST_TOKEN", "").strip()
TINVEST_URL = os.getenv(
    "TINVEST_URL", "https://invest-public-api.tbank.ru/rest/tinkoff.public.invest.api.contract.v1."
)
DATA_DIR = ROOT / "data"
DATA_DIR.mkdir(exist_ok=True)
DB_PATH = DATA_DIR / "cache.sqlite"
WEB_DIR = ROOT / "web"

# Мосбиржа и T-Bank используют сертификаты НУЦ Минцифры. Доверяем этому корню
# только внутри приложения: certifi + официальный Russian Trusted Root CA.
RU_ROOT_CA = ROOT / "certs" / "russian_trusted_root_ca.pem"


def ssl_context() -> ssl.SSLContext:
    ctx = ssl.create_default_context(cafile=certifi.where())
    if RU_ROOT_CA.exists():
        ctx.load_verify_locations(cafile=str(RU_ROOT_CA))
    return ctx


_SSL = ssl_context()
UA = "Mozilla/5.0 (Macintosh; Intel Mac OS X 14_0) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/126 Safari/537.36"


def http_client(**kw) -> httpx.Client:
    kw.setdefault("timeout", httpx.Timeout(30, connect=10))
    kw.setdefault("headers", {"User-Agent": UA})
    return httpx.Client(verify=_SSL, follow_redirects=True, **kw)


def get(client: httpx.Client, url: str, **kw) -> httpx.Response:
    """GET с повторами при сетевых сбоях."""
    import time

    for attempt in range(4):
        try:
            return client.get(url, **kw)
        except httpx.TransportError:
            if attempt == 3:
                raise
            time.sleep(1.5 * (attempt + 1))
    raise RuntimeError("unreachable")
