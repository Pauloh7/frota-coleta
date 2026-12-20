"""A frota inteira contra o site-alvo: fila, vários workers, ritmo, novas tentativas e veredito.

Nos cenários `ok`, cada item coletado é comparado campo a campo com os dados que o site
gerou. Nos outros, o veredito nunca pode ser `ok`.
"""

from __future__ import annotations

import asyncio
from decimal import Decimal

from alvo.app import Falhas, gerar_avisos
from frota import estado
from frota.coletor import BaixadorHttp
from frota.config import Config
from frota.fila import Fila
from frota.fontes import FONTES
from frota.tarefas import Tarefa
from frota.worker import rodar

from .conftest import site_alvo

RAPIDO = Config(
    intervalo_dominio_ms=1,
    espera_base_s=0.01,
    espera_max_s=0.2,
    max_tentativas=15,
    prazo_reserva_ms=30_000,
    concorrencia=4,
)


async def coletar(redis, base: str, workers: int = 3, config: Config = RAPIDO, antes=None) -> dict:
    fila = Fila(redis, config.prazo_reserva_ms)
    await fila.iniciar()
    execucao = await estado.criar_execucao(redis, fila, FONTES["avisos"], url=f"{base}/avisos")
    if antes:
        await antes(fila, execucao)
    baixadores = [BaixadorHttp(timeout_s=10) for _ in range(workers)]
    try:
        await asyncio.wait_for(
            asyncio.gather(
                *(rodar(redis, b, config, ate_esvaziar=True, nome=f"w{i}") for i, b in enumerate(baixadores))
            ),
            timeout=120,
        )
    finally:
        for b in baixadores:
            await b.fechar()
    v = await estado.veredito(redis, fila, execucao)
    v["itens"] = await estado.itens(redis, execucao)
    return v


def esperado(quantidade: int) -> list[dict]:
    return sorted(
        ({**a, "valor": f"{Decimal(a['valor']):.2f}"} for a in gerar_avisos(quantidade, semente=7)),
        key=lambda a: int(a["id"]),
    )


async def test_sem_falhas_coleta_tudo_igual_a_fonte(redis):
    with site_alvo(130) as (base, _):
        v = await coletar(redis, base)
    assert v["situacao"] == "ok", v
    assert v["itens"] == esperado(130)


async def test_falhas_passageiras_terminam_ok_e_iguais_a_fonte(redis):
    falhas = Falhas(limite_rps=300, prob_5xx=0.2, prob_truncar=0.3, prob_bloqueio=0.1)
    with site_alvo(130, falhas) as (base, app):
        v = await coletar(redis, base)
        contagem = dict(app.state.contagem)
    assert v["situacao"] == "ok", v
    assert v["itens"] == esperado(130)
    # As falhas de fato aconteceram: o teste não passou por sorte de não ter falha.
    assert contagem.get("503", 0) > 0 and contagem.get("bloqueio", 0) > 0
    assert contagem.get("listagem_truncada", 0) > 0


async def test_limite_do_site_sem_retry_after_termina_ok_sem_gastar_tentativas(redis):
    # Como o Apache do diariomunicipal.com.br em 20/12/2026: 429 sem Retry-After, e quem
    # passa do limite fica de castigo. Todos os workers saem do mesmo IP (127.0.0.1).
    falhas = Falhas(limite_rps=40, retry_after=False, castigo_s=0.3)
    config = Config(**{**RAPIDO.__dict__, "max_tentativas": 2, "espera_429_s": 0.2, "espera_429_max_s": 1.0})
    with site_alvo(130, falhas) as (base, app):
        v = await coletar(redis, base, config=config)
        contagem = dict(app.state.contagem)
    assert v["situacao"] == "ok", v
    assert v["itens"] == esperado(130)
    assert contagem.get("429", 0) > 0  # o limite de fato foi atingido
    # O ritmo aprendeu: cada vez que o site recusa, os 12 pedidos em voo (3 workers × 4)
    # voltam com 429, mas a frota para e desacelera, em vez de insistir no castigo.
    # Na primeira coleta real (pausa fixa de 1 s) foram 956 recusas para 486 respostas boas.
    assert contagem["429"] < (contagem["listagem"] + contagem["detalhe"]) / 2, contagem


async def test_layout_trocado_nunca_fecha_ok(redis):
    with site_alvo(130, Falhas(layout_v2_desde=3)) as (base, _):
        v = await coletar(redis, base)
    assert v["situacao"] == "incompleto", v
    assert v["listados"] == 40 and v["total_anunciado"] == 130
    assert v["mortas_por_motivo"] == {"EstruturaDesconhecida": 5}


async def test_bloqueio_permanente_e_erro(redis):
    config = Config(**{**RAPIDO.__dict__, "max_tentativas": 3})
    with site_alvo(130, Falhas(prob_bloqueio=1.0)) as (base, _):
        v = await coletar(redis, base, config=config)
    assert v["situacao"] == "erro", v
    assert v["mortas_por_motivo"] == {"Bloqueio (após 3 tentativas)": 1}


async def test_site_vazio_com_mensagem_e_vazio_confirmado(redis):
    with site_alvo(0) as (base, _):
        v = await coletar(redis, base)
    assert v["situacao"] == "vazio_confirmado", v


async def test_tarefa_presa_num_worker_morto_e_recuperada(redis):
    config = Config(**{**RAPIDO.__dict__, "prazo_reserva_ms": 300})

    async def worker_que_morre(fila: Fila, execucao: str) -> None:
        # Reserva a primeira página e "morre" sem confirmar.
        assert await fila.reservar("morto", bloquear_ms=10)

    with site_alvo(130) as (base, _):
        v = await coletar(redis, base, config=config, antes=worker_que_morre)
    assert v["situacao"] == "ok", v
    assert v["itens"] == esperado(130)


async def test_aviso_listado_que_da_404_impede_ok(redis):
    async def aviso_fantasma(fila: Fila, execucao: str) -> None:
        await fila.publicar(Tarefa(execucao=execucao, tipo="detalhe", url=f"{base}/avisos/999999"))

    with site_alvo(130) as (base, _):
        v = await coletar(redis, base, antes=aviso_fantasma)
    assert v["situacao"] == "incompleto", v
    assert v["mortas_por_motivo"] == {"Status404": 1}
