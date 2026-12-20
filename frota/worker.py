"""Worker: reserva uma tarefa, baixa, lê, publica as próximas e decide o desfecho.

Desfechos de uma tarefa:
- concluída: a página foi lida por inteiro;
- reagendada: falha que pode passar (rede, 5xx, página incompleta, bloqueio), com
  espera exponencial e sorteio, até `max_tentativas`;
- adiada: o site pediu para ir mais devagar (429). A frota toda pausa o domínio e dobra
  o intervalo (ver ritmo.py); a tarefa volta depois sem gastar tentativa, até `max_adiamentos`;
- morta: falha que tentar de novo não resolve (layout desconhecido, página que se
  contradiz, 404 de algo que a listagem mostrou), ou tentativas esgotadas. Fica
  registrada com o motivo e impede o veredito `ok`.
"""

from __future__ import annotations

import asyncio
import logging
import os
import random
import socket
import time

from redis.asyncio import Redis

from . import estado, metricas
from .coletor import Baixador, Resposta
from .config import Config
from .fila import Fila, Reserva
from .fontes import FONTES
from .fontes.base import FalhaLeitura
from .ritmo import aguardar_vez, dominio, intervalo_atual, registrar_429, registrar_ok
from .tarefas import Tarefa

log = logging.getLogger("frota.worker")


class Falha(Exception):
    def __init__(
        self, classe: str, detalhe: str, transitoria: bool, espera_minima_s: float = 0.0, adiamento: bool = False
    ):
        super().__init__(f"{classe}: {detalhe}")
        self.classe = classe
        self.detalhe = detalhe
        self.transitoria = transitoria
        self.espera_minima_s = espera_minima_s
        self.adiamento = adiamento  # falha do site (429), não da tarefa


def _retry_after(resposta: Resposta) -> float | None:
    """Segundos do Retry-After, ou None se o site não mandou (ou mandou em formato de data)."""
    valor = resposta.cabecalhos.get("retry-after", "")
    try:
        return max(0.0, float(valor))
    except ValueError:
        return None


def _classificar_status(resposta: Resposta) -> str:
    if resposta.status is None:
        return "rede"
    if resposta.status == 200:
        return "ok"
    if resposta.status == 429:
        return "429"
    if 500 <= resposta.status <= 599:
        return "5xx"
    if resposta.status == 404:
        return "404"
    return "outro"


class Worker:
    def __init__(self, redis: Redis, fila: Fila, baixador: Baixador, config: Config):
        self.r = redis
        self.fila = fila
        self.baixador = baixador
        self.config = config

    def _espera(self, tentativas: int) -> float:
        base = min(self.config.espera_max_s, self.config.espera_base_s * 2**tentativas)
        return base * (0.5 + random.random())

    async def _baixar(self, url: str) -> Resposta:
        dom = dominio(url)
        c = self.config
        esperado = await aguardar_vez(self.r, dom, c.intervalo_dominio_ms)
        metricas.ESPERA_RITMO.labels(dom).observe(esperado)
        inicio = time.perf_counter()
        resposta = await self.baixador.baixar(url)
        metricas.LATENCIA.labels(dom).observe(time.perf_counter() - inicio)
        resultado = _classificar_status(resposta)
        metricas.REQUISICOES.labels(dom, resultado).inc()

        if resultado == "ok":
            metricas.INTERVALO.labels(dom).set(await registrar_ok(self.r, dom, c.intervalo_dominio_ms) / 1000)
            return resposta
        if resultado == "rede":
            raise Falha("Rede", resposta.erro_rede or "sem resposta", transitoria=True)
        if resultado == "429":
            informado = _retry_after(resposta)
            pausa = await registrar_429(
                self.r, dom, informado, c.intervalo_dominio_ms, c.intervalo_max_ms, c.espera_429_s, c.espera_429_max_s
            )
            metricas.INTERVALO.labels(dom).set(await intervalo_atual(self.r, dom, c.intervalo_dominio_ms) / 1000)
            origem = "Retry-After" if informado is not None else "sem Retry-After, pausa"
            raise Falha("Limite429", f"{origem} {pausa:g}s", transitoria=True, espera_minima_s=pausa, adiamento=True)
        if resultado == "5xx":
            raise Falha("Servidor5xx", f"status {resposta.status}", transitoria=True)
        # 404 de uma URL que veio da própria listagem não prova que o aviso não existe:
        # é contradição do site e precisa de alguém olhando.
        raise Falha(f"Status{resposta.status}", f"status {resposta.status} em {url}", transitoria=False)

    async def _executar(self, t: Tarefa) -> None:
        fonte = FONTES.get(t.fonte)
        if fonte is None:
            raise Falha("FonteDesconhecida", t.fonte, transitoria=False)
        resposta = await self._baixar(t.url)
        try:
            # Ler pode ser pesado (PDF de centenas de páginas): numa thread, para não parar o laço.
            leitura = await asyncio.to_thread(fonte.ler, t, resposta)
        except FalhaLeitura as e:
            metricas.FALHAS_LEITURA.labels(t.tipo, type(e).__name__).inc()
            raise Falha(type(e).__name__, e.motivo, transitoria=e.transitoria) from e
        # Grava o que leu antes de publicar as próximas: se o worker morrer no meio, a tarefa
        # volta e repete as duas coisas (gravar por id e publicar com dedupe não duplicam nada).
        await estado.registrar(self.r, t.execucao, leitura)
        for nova in leitura.novas:
            await self.fila.publicar(nova)

    async def processar(self, reserva: Reserva) -> str:
        t = reserva.tarefa
        try:
            await self._executar(t)
        except Falha as f:
            if f.adiamento and t.adiamentos + 1 < self.config.max_adiamentos:
                # Volta depois da pausa do domínio, espalhada para não voltarem todas juntas.
                espera = f.espera_minima_s * (1 + random.random())
                await self.fila.reagendar(reserva, str(f), espera, adiamento=True)
                metricas.TAREFAS.labels(t.tipo, "adiada").inc()
                return "adiada"
            if f.transitoria and not f.adiamento and t.tentativas + 1 < self.config.max_tentativas:
                await self.fila.reagendar(reserva, str(f), max(f.espera_minima_s, self._espera(t.tentativas)))
                metricas.TAREFAS.labels(t.tipo, "reagendada").inc()
                return "reagendada"
            if not f.transitoria:
                motivo = str(f)
            elif f.adiamento:
                motivo = f"{f.classe} (após {t.adiamentos + 1} adiamentos): {f.detalhe}"
            else:
                motivo = f"{f.classe} (após {t.tentativas + 1} tentativas): {f.detalhe}"
            await self.fila.matar(reserva, motivo)
            metricas.TAREFAS.labels(t.tipo, "morta").inc()
            log.warning("tarefa morta: %s %s — %s", t.tipo, t.url, motivo)
            return "morta"
        await self.fila.concluir(reserva)
        metricas.TAREFAS.labels(t.tipo, "concluida").inc()
        return "concluida"

    async def laco(self, consumidor: str, ate_esvaziar: bool, parar: asyncio.Event) -> None:
        while not parar.is_set():
            await self.fila.liberar_agendadas()
            reserva = await self.fila.reservar(consumidor, bloquear_ms=200)
            if reserva is None:
                pendentes = await self.fila.pendentes()
                metricas.PENDENTES.set(pendentes)
                if ate_esvaziar and pendentes == 0:
                    return
                continue
            try:
                await self.processar(reserva)
            except Exception:
                # Erro do próprio código: a tarefa fica reservada e outro worker a recupera
                # depois do prazo de reserva. Não vira sucesso nem some.
                log.exception("erro inesperado em %s", reserva.tarefa.url)


async def rodar(
    redis: Redis,
    baixador: Baixador,
    config: Config,
    ate_esvaziar: bool = False,
    parar: asyncio.Event | None = None,
    nome: str | None = None,
) -> None:
    fila = Fila(redis, config.prazo_reserva_ms)
    await fila.iniciar()
    worker = Worker(redis, fila, baixador, config)
    parar = parar or asyncio.Event()
    base = nome or f"{socket.gethostname()}-{os.getpid()}"
    await asyncio.gather(*(worker.laco(f"{base}-{i}", ate_esvaziar, parar) for i in range(config.concorrencia)))
