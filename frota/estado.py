"""O que a execução já coletou, guardado no Redis, e o veredito de completude.

Uma execução só termina como `ok` quando:
- todo grupo esperado teve um total anunciado, e nenhum grupo teve dois totais diferentes;
- em cada grupo, os ids distintos lidos nas listagens = o total anunciado;
- os detalhes lidos = os ids listados (mesmo conjunto);
- se a fonte tem conferência independente (a edição em PDF), todas as conferências
  esperadas foram lidas, e o conjunto de ids delas = o conjunto dos listados;
- nenhuma tarefa morreu.

Chaves por execução (`frota:exec:{id}:...`): `meta`, `grupos` (set), `anuncios`
(hash grupo → total), `conflitos` (set), `listados` (hash id → grupo), `itens`
(hash id → json), `conf_esperadas`, `conf_lidas` e `conferencia` (sets).
"""

from __future__ import annotations

import json
import secrets
from collections import Counter
from datetime import UTC, datetime

from redis.asyncio import Redis

from .fila import Fila, chave_exec
from .fontes.base import Fonte, Leitura


async def criar_execucao(redis: Redis, fila: Fila, fonte: Fonte, **parametros: str) -> str:
    agora = datetime.now(UTC)
    execucao = f"{agora:%Y%m%dT%H%M%SZ}-{secrets.token_hex(2)}"
    await redis.hset(
        chave_exec(execucao, "meta"),
        mapping={
            "fonte": fonte.nome,
            "parametros": json.dumps(parametros, ensure_ascii=False),
            "criada_em": agora.isoformat(timespec="seconds"),
        },
    )
    await redis.zadd("frota:execucoes", {execucao: agora.timestamp()})
    for tarefa in fonte.semear(execucao, **parametros):
        await fila.publicar(tarefa)
    return execucao


async def registrar(redis: Redis, execucao: str, leitura: Leitura) -> None:
    k = lambda nome: chave_exec(execucao, nome)
    for grupo, total in leitura.anuncios.items():
        await redis.hsetnx(k("anuncios"), grupo, total)
        guardado = await redis.hget(k("anuncios"), grupo)
        if int(guardado) != total:
            await redis.sadd(k("conflitos"), f"{grupo}: {guardado} e {total}")
    async with redis.pipeline(transaction=True) as p:
        if leitura.grupos_esperados:
            p.sadd(k("grupos"), *leitura.grupos_esperados)
        if leitura.listados:
            p.hset(k("listados"), mapping=leitura.listados)
        if leitura.itens:
            p.hset(k("itens"), mapping={i["id"]: json.dumps(i, ensure_ascii=False) for i in leitura.itens})
        if leitura.conferencias_esperadas:
            p.sadd(k("conf_esperadas"), *leitura.conferencias_esperadas)
        if leitura.conferencia:
            p.sadd(k("conferencia"), *leitura.conferencia)
        if leitura.conferencias_lidas:
            p.sadd(k("conf_lidas"), *leitura.conferencias_lidas)
        await p.execute()


async def itens(redis: Redis, execucao: str) -> list[dict]:
    brutos = await redis.hgetall(chave_exec(execucao, "itens"))
    return sorted((json.loads(v) for v in brutos.values()), key=lambda i: (len(i["id"]), i["id"]))


def _amostra(valores, n: int = 30) -> list[str]:
    return sorted(valores, key=lambda v: (len(v), v))[:n]


async def veredito(redis: Redis, fila: Fila, execucao: str) -> dict:
    k = lambda nome: chave_exec(execucao, nome)
    meta = await redis.hgetall(k("meta"))
    if not meta:
        return {"execucao": execucao, "situacao": "inexistente"}
    abertas = await fila.abertas(execucao)
    mortas = await fila.mortas(execucao)
    grupos = await redis.smembers(k("grupos"))
    anuncios = {g: int(t) for g, t in (await redis.hgetall(k("anuncios"))).items()}
    conflitos = await redis.smembers(k("conflitos"))
    listados = await redis.hgetall(k("listados"))
    detalhados = set(await redis.hkeys(k("itens")))
    conf_esperadas = await redis.smembers(k("conf_esperadas"))
    conf_lidas = await redis.smembers(k("conf_lidas"))
    conferencia = await redis.smembers(k("conferencia"))

    por_grupo = Counter(listados.values())
    sem_anuncio = grupos - anuncios.keys()
    divergentes = {g: (anuncios[g], por_grupo.get(g, 0)) for g in anuncios if anuncios[g] != por_grupo.get(g, 0)}
    ids = set(listados)
    total = sum(anuncios.values())

    problemas: list[str] = []
    if sem_anuncio:
        problemas.append(f"{len(sem_anuncio)} grupos sem total anunciado")
    if divergentes:
        problemas.append(f"{len(divergentes)} grupos com listados diferente do anunciado")
    if detalhados != ids:
        problemas.append(
            f"{len(ids - detalhados)} listados sem detalhe, {len(detalhados - ids)} detalhes fora da listagem"
        )
    if mortas:
        problemas.append(f"{len(mortas)} tarefas mortas")
    if conf_esperadas - conf_lidas:
        problemas.append(f"{len(conf_esperadas - conf_lidas)} conferências não lidas")

    if abertas:
        situacao, motivo = "em_andamento", f"{abertas} tarefas ainda abertas"
    elif not grupos and not anuncios:
        situacao, motivo = "erro", "nenhum grupo foi lido (a primeira página não foi lida)"
    elif conflitos:
        situacao, motivo = "suspeito", f"o site anunciou totais diferentes para o mesmo grupo: {sorted(conflitos)[:5]}"
    elif conf_esperadas and conf_esperadas <= conf_lidas and conferencia != ids:
        situacao = "suspeito"
        motivo = (
            f"a conferência independente tem {len(conferencia - ids)} ids que a listagem não tem "
            f"e não tem {len(ids - conferencia)} que a listagem tem"
        )
    elif problemas:
        situacao, motivo = "incompleto", "; ".join(problemas)
    elif total == 0:
        situacao, motivo = "vazio_confirmado", "todos os grupos anunciaram zero, com a mensagem exata do site"
    else:
        partes = [f"anunciado = listados = detalhados = {total} em {len(anuncios)} grupos"]
        if conf_esperadas:
            partes.append(f"igual aos {len(conferencia)} ids de {len(conf_lidas)} conferências independentes")
        situacao, motivo = "ok", ", ".join(partes)

    return {
        "execucao": execucao,
        "situacao": situacao,
        "motivo": motivo,
        "fonte": meta["fonte"],
        "parametros": json.loads(meta["parametros"]),
        "criada_em": meta["criada_em"],
        "grupos": len(grupos),
        "total_anunciado": total,
        "listados": len(ids),
        "detalhados": len(detalhados),
        "grupos_sem_anuncio": _amostra(sem_anuncio),
        "grupos_divergentes": dict(sorted(divergentes.items())[:30]),
        "faltam_detalhe": _amostra(ids - detalhados),
        "detalhes_fora_da_listagem": _amostra(detalhados - ids),
        "conferencias": {"esperadas": len(conf_esperadas), "lidas": len(conf_lidas), "ids": len(conferencia)},
        "na_conferencia_e_nao_na_listagem": _amostra(conferencia - ids),
        "na_listagem_e_nao_na_conferencia": _amostra(ids - conferencia) if conf_esperadas else [],
        "tarefas_abertas": abertas,
        "tarefas_mortas": len(mortas),
        "mortas_por_motivo": _contar_motivos(mortas),
    }


def _contar_motivos(mortas: dict[str, dict]) -> dict[str, int]:
    contagem = Counter(m["motivo"].split(":", 1)[0] for m in mortas.values())
    return dict(contagem.most_common())
