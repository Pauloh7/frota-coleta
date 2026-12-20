from __future__ import annotations

import asyncio
import time

from frota.fila import Fila
from frota.ritmo import aguardar_vez, intervalo_atual, pausar_dominio, registrar_429, registrar_ok
from frota.tarefas import Tarefa


def tarefa(url="http://alvo/avisos/1", tipo="detalhe"):
    return Tarefa(execucao="e1", tipo=tipo, url=url)


async def nova_fila(redis, prazo_ms=30_000):
    fila = Fila(redis, prazo_ms)
    await fila.iniciar()
    await fila.iniciar()  # idempotente
    return fila


async def test_publicar_nao_repete_a_mesma_url(redis):
    fila = await nova_fila(redis)
    assert await fila.publicar(tarefa())
    assert not await fila.publicar(tarefa())
    assert await fila.pendentes() == 1
    assert await fila.abertas("e1") == 1


async def test_concluir_tira_do_stream_e_das_abertas(redis):
    fila = await nova_fila(redis)
    await fila.publicar(tarefa())
    reserva = await fila.reservar("c1", bloquear_ms=10)
    assert reserva and reserva.tarefa.url.endswith("/1")
    assert await fila.pendentes() == 1  # reservada ainda conta como pendente
    await fila.concluir(reserva)
    assert await fila.pendentes() == 0
    assert await fila.abertas("e1") == 0


async def test_reagendada_so_volta_depois_da_espera(redis):
    fila = await nova_fila(redis)
    await fila.publicar(tarefa())
    reserva = await fila.reservar("c1", bloquear_ms=10)
    await fila.reagendar(reserva, "Servidor5xx: status 503", espera_s=0.3)
    assert await fila.abertas("e1") == 1
    assert await fila.pendentes() == 1
    await fila.liberar_agendadas()
    assert await fila.reservar("c1", bloquear_ms=10) is None
    await asyncio.sleep(0.35)
    assert await fila.liberar_agendadas() == 1
    de_novo = await fila.reservar("c1", bloquear_ms=10)
    assert de_novo.tarefa.tentativas == 1
    assert de_novo.tarefa.ultima_falha.startswith("Servidor5xx")


async def test_morta_fica_registrada_com_motivo(redis):
    fila = await nova_fila(redis)
    await fila.publicar(tarefa())
    reserva = await fila.reservar("c1", bloquear_ms=10)
    await fila.matar(reserva, "EstruturaDesconhecida: tabela sumiu")
    assert await fila.pendentes() == 0
    assert await fila.abertas("e1") == 0
    mortas = await fila.mortas("e1")
    assert next(iter(mortas.values()))["motivo"] == "EstruturaDesconhecida: tabela sumiu"


async def test_tarefa_de_worker_morto_volta_para_outro(redis):
    fila = await nova_fila(redis, prazo_ms=50)
    await fila.publicar(tarefa())
    assert await fila.reservar("morto", bloquear_ms=10)  # reserva e nunca confirma
    assert await fila.reservar("vivo", bloquear_ms=10) is None  # ainda no prazo
    await asyncio.sleep(0.1)
    recuperada = await fila.reservar("vivo", bloquear_ms=10)
    assert recuperada and recuperada.tarefa.url.endswith("/1")


async def test_concluir_duas_vezes_nao_estraga_a_conta(redis):
    fila = await nova_fila(redis, prazo_ms=50)
    await fila.publicar(tarefa())
    await fila.publicar(tarefa("http://alvo/avisos/2"))
    lenta = await fila.reservar("lento", bloquear_ms=10)
    await asyncio.sleep(0.1)
    copia = await fila.reservar("rapido", bloquear_ms=10)
    assert copia.id_mensagem == lenta.id_mensagem
    await fila.concluir(copia)
    await fila.concluir(lenta)
    assert await fila.abertas("e1") == 1  # a outra tarefa continua aberta


async def test_ritmo_por_dominio_vale_para_todos(redis):
    inicio = time.perf_counter()
    await aguardar_vez(redis, "alvo", 200)
    await aguardar_vez(redis, "alvo", 200)
    assert time.perf_counter() - inicio >= 0.18
    inicio = time.perf_counter()
    await aguardar_vez(redis, "outro", 200)  # outro domínio não espera
    assert time.perf_counter() - inicio < 0.1


async def test_429_pausa_o_dominio(redis):
    await pausar_dominio(redis, "alvo", 0.3)
    inicio = time.perf_counter()
    await aguardar_vez(redis, "alvo", 1)
    assert time.perf_counter() - inicio >= 0.25


async def test_429_seguidos_sem_retry_after_dobram_a_pausa_e_mexem_no_ritmo_uma_vez(redis):
    args = {"minimo_ms": 100, "intervalo_max_ms": 1000, "base_s": 30, "max_s": 100}
    pausas = []
    for _ in range(4):
        pausas.append(await registrar_429(redis, "alvo", None, **args))
        await redis.delete("frota:ritmo:alvo:freio")  # a pausa acabou e o site recusou de novo
    assert pausas == [30, 60, 100, 100]
    # O site ainda de castigo recusa a qualquer ritmo: só o primeiro 429 dobra o intervalo.
    assert await intervalo_atual(redis, "alvo", 100) == 200
    assert int(await redis.get("frota:ritmo:alvo:piso")) == 150
    assert await redis.pttl("frota:ritmo:alvo") > 90_000  # a frota toda está em pausa


async def test_429_com_retry_after_usa_o_prazo_do_site(redis):
    pausa = await registrar_429(redis, "alvo", 7, minimo_ms=100, intervalo_max_ms=1000, base_s=30, max_s=100)
    assert pausa == 7


async def test_resposta_ok_zera_a_sequencia_e_alivia_o_intervalo(redis):
    args = {"minimo_ms": 100, "intervalo_max_ms": 10_000, "base_s": 30, "max_s": 900}
    for _ in range(2):  # dois 429, cada um depois de uma resposta boa
        await registrar_429(redis, "alvo", None, **args)
        await redis.delete("frota:ritmo:alvo:freio", "frota:ritmo:alvo:seq429")
    assert await intervalo_atual(redis, "alvo", 100) == 400
    assert await registrar_ok(redis, "alvo", 100) == 392
    assert await registrar_429(redis, "alvo", None, **args) == 30  # sequência zerada: volta à pausa base
    for _ in range(200):
        await registrar_ok(redis, "alvo", 100)
    # Não volta ao mínimo: para no piso, 1,5 vez o intervalo em que veio o último 429 (392).
    assert await intervalo_atual(redis, "alvo", 100) == 588


async def test_sem_429_o_intervalo_volta_ao_minimo(redis):
    await redis.set("frota:ritmo:alvo:intervalo", 400)
    for _ in range(200):
        await registrar_ok(redis, "alvo", 100)
    assert await intervalo_atual(redis, "alvo", 100) == 100


async def test_rajada_de_429_conta_uma_vez(redis):
    args = {"minimo_ms": 100, "intervalo_max_ms": 10_000, "base_s": 30, "max_s": 900}
    pausas = [await registrar_429(redis, "alvo", None, **args) for _ in range(12)]  # 12 pedidos em voo
    assert pausas[0] == 30 and all(0 < p <= 30 for p in pausas[1:])
    assert await intervalo_atual(redis, "alvo", 100) == 200  # dobrou uma vez, não 12
