"""Download HTTP com curl_cffi (impressão TLS/HTTP2 de um Chrome)."""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Protocol

from curl_cffi import CurlHttpVersion
from curl_cffi.requests import AsyncSession
from curl_cffi.requests.exceptions import RequestException


@dataclass
class Resposta:
    url: str
    status: int | None  # None = falha de rede, sem resposta
    texto: str = ""
    conteudo: bytes = b""
    cabecalhos: dict[str, str] = field(default_factory=dict)
    erro_rede: str | None = None


class Baixador(Protocol):
    async def baixar(self, url: str) -> Resposta: ...


class BaixadorHttp:
    def __init__(self, timeout_s: float = 20.0, impersonate: str = "chrome"):
        self.sessao = AsyncSession(impersonate=impersonate, timeout=timeout_s)

    async def baixar(self, url: str) -> Resposta:
        extras = {}
        if url.startswith("http://"):
            # Sem TLS não há ALPN, e o curl tentaria HTTP/2 por Upgrade: h2c, que
            # servidores como o uvicorn recusam. Em https o HTTP/2 vem pelo ALPN.
            extras["http_version"] = CurlHttpVersion.V1_1
        try:
            r = await self.sessao.get(url, allow_redirects=True, **extras)
        except RequestException as e:
            return Resposta(url=url, status=None, erro_rede=f"{type(e).__name__}: {e}")
        return Resposta(
            url=url,
            status=r.status_code,
            texto=r.text,
            conteudo=r.content,
            cabecalhos={k.lower(): v for k, v in r.headers.items()},
        )

    async def fechar(self) -> None:
        await self.sessao.close()
