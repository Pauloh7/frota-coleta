"""Ritmo por domínio, valendo para a frota inteira, e que se ajusta ao que o site aguenta.

Vez: cada requisição a um domínio precisa antes pegar a chave `frota:ritmo:{dom}` com
SET NX PX: só um worker consegue por intervalo.

Intervalo adaptativo (AIMD): `frota:ritmo:{dom}:intervalo` começa no mínimo configurado,
dobra no primeiro 429 de uma sequência (até `intervalo_max_ms`) e cai 2% a cada resposta ok. Não cai abaixo do
mínimo nem do piso aprendido (`frota:ritmo:{dom}:piso`): 1,5 vez o intervalo em que veio o
último 429. Sem o piso, a frota voltaria a acelerar até o mesmo limite e levaria outro
castigo; no diariomunicipal.com.br, os dois castigos duraram de 15 a 30 min (20/12/2026).

Pausa no 429: com Retry-After, a frota toda espera esse prazo. Sem ele (o Apache do
diariomunicipal.com.br não manda, visto em 20/12/2026), a pausa começa em `base_s` e
dobra a cada 429 seguido (`frota:ritmo:{dom}:seq429`), até `max_s`. Uma resposta ok zera
a sequência. Pausar só 1 s e voltar a bater mantém o bloqueio aceso.
"""

from __future__ import annotations

import asyncio
from urllib.parse import urlsplit

from redis.asyncio import Redis

FATOR_ALIVIO = 0.98
VALIDADE_S = 3600  # o ritmo aprendido vale por uma hora sem requisições


def dominio(url: str) -> str:
    return urlsplit(url).netloc.lower()


def _chave(dom: str, sufixo: str = "") -> str:
    return f"frota:ritmo:{dom}{':' + sufixo if sufixo else ''}"


async def intervalo_atual(redis: Redis, dom: str, minimo_ms: int) -> int:
    valor = await redis.get(_chave(dom, "intervalo"))
    return max(minimo_ms, int(valor)) if valor else minimo_ms


async def aguardar_vez(redis: Redis, dom: str, minimo_ms: int) -> float:
    """Espera até poder fazer uma requisição ao domínio. Devolve quantos segundos esperou."""
    esperado = 0.0
    while True:
        intervalo = await intervalo_atual(redis, dom, minimo_ms)
        if await redis.set(_chave(dom), "1", nx=True, px=max(1, intervalo)):
            return esperado
        restante_ms = await redis.pttl(_chave(dom))
        pausa = max(restante_ms, 5) / 1000 if restante_ms > 0 else 0.005
        await asyncio.sleep(pausa)
        esperado += pausa


async def pausar_dominio(redis: Redis, dom: str, segundos: float) -> None:
    """Faz a frota toda esperar `segundos` antes da próxima requisição ao domínio."""
    await redis.set(_chave(dom), "429", px=max(1, int(segundos * 1000)))


async def registrar_429(
    redis: Redis,
    dom: str,
    retry_after_s: float | None,
    minimo_ms: int,
    intervalo_max_ms: int,
    base_s: float,
    max_s: float,
) -> float:
    """Dobra o intervalo, pausa o domínio e devolve a pausa aplicada, em segundos.

    Os pedidos que já estavam em voo quando o site começou a recusar voltam todos com
    429: a rajada conta uma vez só. Enquanto a pausa de um 429 está valendo
    (`frota:ritmo:{dom}:freio`), outro 429 só devolve o que falta dela.
    """
    restante_ms = await redis.pttl(_chave(dom, "freio"))
    if restante_ms > 0:
        return restante_ms / 1000
    seq = await redis.incr(_chave(dom, "seq429"))
    await redis.expire(_chave(dom, "seq429"), VALIDADE_S)
    if seq == 1:
        # Só o 429 que veio logo depois de uma resposta boa diz algo sobre o ritmo. Os
        # seguintes (o site ainda de castigo) chegam a qualquer ritmo: só alongam a pausa.
        atual = await intervalo_atual(redis, dom, minimo_ms)
        piso = int(await redis.get(_chave(dom, "piso")) or 0)
        await redis.set(_chave(dom, "piso"), min(intervalo_max_ms, max(piso, int(atual * 1.5))), ex=VALIDADE_S)
        await redis.set(_chave(dom, "intervalo"), min(intervalo_max_ms, max(atual * 2, minimo_ms)), ex=VALIDADE_S)
    pausa = retry_after_s if retry_after_s is not None else min(max_s, base_s * 2 ** (seq - 1))
    await redis.set(_chave(dom, "freio"), "1", px=max(1, int(pausa * 1000)))
    await pausar_dominio(redis, dom, pausa)
    return pausa


async def registrar_ok(redis: Redis, dom: str, minimo_ms: int) -> int:
    """Zera a sequência de 429 e alivia o intervalo. Devolve o intervalo novo, em ms."""
    await redis.delete(_chave(dom, "seq429"))
    atual = await intervalo_atual(redis, dom, minimo_ms)
    piso = int(await redis.get(_chave(dom, "piso")) or 0)
    novo = max(minimo_ms, piso, int(atual * FATOR_ALIVIO))
    if novo != atual:
        await redis.set(_chave(dom, "intervalo"), novo, ex=VALIDADE_S)
    return novo
