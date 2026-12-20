"""Configuração lida do ambiente, com valores padrão para rodar local."""

from __future__ import annotations

import os
from dataclasses import dataclass


def _int(nome: str, padrao: int) -> int:
    return int(os.environ.get(nome, padrao))


def _float(nome: str, padrao: float) -> float:
    return float(os.environ.get(nome, padrao))


@dataclass(frozen=True)
class Config:
    # 127.0.0.1 e não localhost: no Windows, o cliente async tenta antes ::1, e o
    # encaminhamento IPv6 do Docker Desktop não responde (timeout, medido em 20/12/2026).
    redis_url: str = "redis://127.0.0.1:6379/0"
    # Intervalo mínimo entre duas requisições ao mesmo domínio, somando a frota inteira.
    intervalo_dominio_ms: int = 50
    # Teto do intervalo adaptativo, que dobra a cada 429 (ver ritmo.py).
    intervalo_max_ms: int = 30_000
    # Pausa da frota num 429 sem Retry-After: começa aqui e dobra a cada 429 seguido.
    espera_429_s: float = 30.0
    espera_429_max_s: float = 1800.0  # castigos do diariomunicipal.com.br de 15 a 30 min (20/12/2026)
    max_tentativas: int = 5
    # 429 não gasta tentativa (o problema é do site, não da tarefa), mas tem teto próprio.
    max_adiamentos: int = 40
    espera_base_s: float = 0.5
    espera_max_s: float = 30.0
    # Tarefa reservada e não confirmada depois disso volta para outro worker (worker morreu).
    prazo_reserva_ms: int = 30_000
    concorrencia: int = 8
    timeout_s: float = 20.0
    metricas_porta: int = 0  # 0 = não expõe /metrics

    @classmethod
    def do_ambiente(cls) -> Config:
        return cls(
            redis_url=os.environ.get("FROTA_REDIS_URL", cls.redis_url),
            intervalo_dominio_ms=_int("FROTA_INTERVALO_DOMINIO_MS", cls.intervalo_dominio_ms),
            intervalo_max_ms=_int("FROTA_INTERVALO_MAX_MS", cls.intervalo_max_ms),
            espera_429_s=_float("FROTA_ESPERA_429_S", cls.espera_429_s),
            espera_429_max_s=_float("FROTA_ESPERA_429_MAX_S", cls.espera_429_max_s),
            max_tentativas=_int("FROTA_MAX_TENTATIVAS", cls.max_tentativas),
            max_adiamentos=_int("FROTA_MAX_ADIAMENTOS", cls.max_adiamentos),
            espera_base_s=_float("FROTA_ESPERA_BASE_S", cls.espera_base_s),
            espera_max_s=_float("FROTA_ESPERA_MAX_S", cls.espera_max_s),
            prazo_reserva_ms=_int("FROTA_PRAZO_RESERVA_MS", cls.prazo_reserva_ms),
            concorrencia=_int("FROTA_CONCORRENCIA", cls.concorrencia),
            timeout_s=_float("FROTA_TIMEOUT_S", cls.timeout_s),
            metricas_porta=_int("FROTA_METRICAS_PORTA", cls.metricas_porta),
        )
