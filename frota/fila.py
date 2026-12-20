"""Fila de tarefas em Redis Streams, compartilhada por todos os workers.

- `frota:tarefas` (stream, grupo `frota`): tarefas prontas. Cada worker reserva com
  XREADGROUP; a tarefa só sai do stream (XACK + XDEL) quando termina, com sucesso ou
  morta. Então XLEN é o tamanho real do trabalho que falta, que o autoscaler pode ler.
- Tarefa reservada por um worker que morreu volta com XAUTOCLAIM depois de
  `prazo_reserva_ms`.
- `frota:agendadas` (sorted set, nota = quando pode rodar): tarefas esperando a próxima
  tentativa. Um worker por vez (trava `frota:relogio`) as devolve ao stream.
- Por execução:
  - `frota:exec:{id}:vistas`  tarefas já publicadas (não publica a mesma URL duas vezes)
  - `frota:exec:{id}:abertas` tarefas que ainda não terminaram. Sai do conjunto com SREM,
                              que pode repetir sem estragar a conta se duas cópias da mesma
                              tarefa terminarem.
  - `frota:exec:{id}:mortas`  tarefa → motivo, das que desistimos
"""

from __future__ import annotations

import json
import time
from dataclasses import dataclass

from redis.asyncio import Redis
from redis.exceptions import ResponseError

from .tarefas import Tarefa

STREAM = "frota:tarefas"
GRUPO = "frota"
AGENDADAS = "frota:agendadas"
RELOGIO = "frota:relogio"


def chave_exec(execucao: str, nome: str) -> str:
    return f"frota:exec:{execucao}:{nome}"


@dataclass
class Reserva:
    id_mensagem: str
    tarefa: Tarefa


class Fila:
    def __init__(self, redis: Redis, prazo_reserva_ms: int = 30_000):
        self.r = redis
        self.prazo_reserva_ms = prazo_reserva_ms

    async def iniciar(self) -> None:
        try:
            await self.r.xgroup_create(STREAM, GRUPO, id="0", mkstream=True)
        except ResponseError as e:
            if "BUSYGROUP" not in str(e):
                raise

    async def publicar(self, tarefa: Tarefa) -> bool:
        """Publica a tarefa, a menos que a mesma URL já tenha sido publicada nesta execução."""
        if not await self.r.sadd(chave_exec(tarefa.execucao, "vistas"), tarefa.chave()):
            return False
        async with self.r.pipeline(transaction=True) as p:
            p.sadd(chave_exec(tarefa.execucao, "abertas"), tarefa.chave())
            p.xadd(STREAM, {"tarefa": tarefa.model_dump_json()})
            await p.execute()
        return True

    async def reservar(self, consumidor: str, bloquear_ms: int = 1000) -> Reserva | None:
        # Primeiro, tarefa esquecida por um worker que morreu.
        _, recuperadas, _ = await self.r.xautoclaim(
            STREAM, GRUPO, consumidor, min_idle_time=self.prazo_reserva_ms, start_id="0-0", count=1
        )
        if recuperadas:
            id_msg, campos = recuperadas[0]
            return Reserva(id_msg, Tarefa.model_validate_json(campos["tarefa"]))
        resposta = await self.r.xreadgroup(GRUPO, consumidor, {STREAM: ">"}, count=1, block=bloquear_ms)
        if not resposta:
            return None
        id_msg, campos = resposta[0][1][0]
        return Reserva(id_msg, Tarefa.model_validate_json(campos["tarefa"]))

    async def concluir(self, reserva: Reserva) -> None:
        t = reserva.tarefa
        async with self.r.pipeline(transaction=True) as p:
            p.srem(chave_exec(t.execucao, "abertas"), t.chave())
            p.xack(STREAM, GRUPO, reserva.id_mensagem)
            p.xdel(STREAM, reserva.id_mensagem)
            await p.execute()

    async def reagendar(self, reserva: Reserva, motivo: str, espera_s: float, adiamento: bool = False) -> None:
        atual = reserva.tarefa
        conta = {"adiamentos": atual.adiamentos + 1} if adiamento else {"tentativas": atual.tentativas + 1}
        t = atual.model_copy(update={**conta, "ultima_falha": motivo})
        async with self.r.pipeline(transaction=True) as p:
            p.zadd(AGENDADAS, {t.model_dump_json(): time.time() + espera_s})
            p.xack(STREAM, GRUPO, reserva.id_mensagem)
            p.xdel(STREAM, reserva.id_mensagem)
            await p.execute()

    async def matar(self, reserva: Reserva, motivo: str) -> None:
        t = reserva.tarefa
        registro = {"tipo": t.tipo, "url": t.url, "motivo": motivo, "tentativas": t.tentativas + 1}
        async with self.r.pipeline(transaction=True) as p:
            p.hset(chave_exec(t.execucao, "mortas"), t.chave(), json.dumps(registro, ensure_ascii=False))
            p.srem(chave_exec(t.execucao, "abertas"), t.chave())
            p.xack(STREAM, GRUPO, reserva.id_mensagem)
            p.xdel(STREAM, reserva.id_mensagem)
            await p.execute()

    async def liberar_agendadas(self, lote: int = 200) -> int:
        """Devolve ao stream as tarefas cuja espera acabou. Só um worker faz isso por vez."""
        if not await self.r.set(RELOGIO, "1", nx=True, px=5000):
            return 0
        try:
            vencidas = await self.r.zrangebyscore(AGENDADAS, 0, time.time(), start=0, num=lote)
            for membro in vencidas:
                async with self.r.pipeline(transaction=True) as p:
                    p.zrem(AGENDADAS, membro)
                    p.xadd(STREAM, {"tarefa": membro})
                    await p.execute()
            return len(vencidas)
        finally:
            await self.r.delete(RELOGIO)

    async def pendentes(self) -> int:
        """Tarefas que faltam na frota toda: no stream (prontas ou reservadas) e agendadas."""
        return await self.r.xlen(STREAM) + await self.r.zcard(AGENDADAS)

    async def abertas(self, execucao: str) -> int:
        return await self.r.scard(chave_exec(execucao, "abertas"))

    async def mortas(self, execucao: str) -> dict[str, dict]:
        brutas = await self.r.hgetall(chave_exec(execucao, "mortas"))
        return {k: json.loads(v) for k, v in brutas.items()}
