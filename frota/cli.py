"""Linha de comando.

python -m frota semear http://localhost:8001/avisos     cria uma execução
python -m frota worker [--ate-esvaziar]                 roda um worker
python -m frota verificar <execucao> [--saida itens.jsonl]
python -m frota demo [--workers 4] [--falhas '{"prob_5xx": 0.1}']
                                                        tudo num processo só, com
                                                        Redis em memória (fakeredis)
                                                        e o site-alvo numa thread
"""

from __future__ import annotations

import argparse
import asyncio
import json
import logging
import sys
import threading
import time
from pathlib import Path

from prometheus_client import start_http_server
from redis.asyncio import Redis

from . import estado
from .coletor import BaixadorHttp
from .config import Config
from .fila import Fila
from .fontes import FONTES
from .worker import rodar


def _redis(config: Config) -> Redis:
    return Redis.from_url(config.redis_url, decode_responses=True)


async def _semear(config: Config, fonte: str, parametros: dict[str, str]) -> None:
    r = _redis(config)
    fila = Fila(r, config.prazo_reserva_ms)
    await fila.iniciar()
    print(await estado.criar_execucao(r, fila, FONTES[fonte], **parametros))
    await r.aclose()


async def _worker(config: Config, ate_esvaziar: bool) -> None:
    if config.metricas_porta:
        start_http_server(config.metricas_porta)
    r = _redis(config)
    baixador = BaixadorHttp(config.timeout_s)
    try:
        await rodar(r, baixador, config, ate_esvaziar=ate_esvaziar)
    finally:
        await baixador.fechar()
        await r.aclose()


async def _verificar(config: Config, execucao: str, saida: Path | None) -> int:
    r = _redis(config)
    v = await estado.veredito(r, Fila(r), execucao)
    if saida:
        with saida.open("w", encoding="utf-8", newline="\n") as f:
            for item in await estado.itens(r, execucao):
                f.write(json.dumps(item, ensure_ascii=False) + "\n")
    await r.aclose()
    print(json.dumps(v, ensure_ascii=False, indent=2))
    return 0 if v["situacao"] in ("ok", "vazio_confirmado") else 1


def _subir_alvo(falhas_json: str, quantidade: int) -> tuple[str, object]:
    import uvicorn

    from alvo.app import Falhas, criar_app

    app = criar_app(quantidade=quantidade, falhas=Falhas.model_validate_json(falhas_json))
    servidor = uvicorn.Server(uvicorn.Config(app, host="127.0.0.1", port=0, log_level="warning"))
    threading.Thread(target=servidor.run, daemon=True).start()
    while not servidor.started:
        time.sleep(0.05)
    porta = servidor.servers[0].sockets[0].getsockname()[1]
    return f"http://127.0.0.1:{porta}", app


async def _demo(config: Config, workers: int, falhas: str, quantidade: int) -> int:
    import fakeredis

    base, app = _subir_alvo(falhas, quantidade)
    r = fakeredis.FakeAsyncRedis(decode_responses=True)
    fila = Fila(r, config.prazo_reserva_ms)
    await fila.iniciar()
    execucao = await estado.criar_execucao(r, fila, FONTES["avisos"], url=f"{base}/avisos")
    inicio = time.perf_counter()
    baixadores = [BaixadorHttp(config.timeout_s) for _ in range(workers)]
    await asyncio.gather(*(rodar(r, b, config, ate_esvaziar=True, nome=f"demo-{i}") for i, b in enumerate(baixadores)))
    duracao = time.perf_counter() - inicio
    for b in baixadores:
        await b.fechar()
    v = await estado.veredito(r, fila, execucao)
    v["duracao_s"] = round(duracao, 1)
    v["respostas_do_site"] = dict(app.state.contagem)
    print(json.dumps(v, ensure_ascii=False, indent=2))
    return 0 if v["situacao"] in ("ok", "vazio_confirmado") else 1


def main(argv: list[str] | None = None) -> int:
    for fluxo in (sys.stdout, sys.stderr):
        fluxo.reconfigure(encoding="utf-8")
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(name)s %(message)s")
    ap = argparse.ArgumentParser(prog="frota")
    sub = ap.add_subparsers(dest="comando", required=True)
    s = sub.add_parser("semear")
    fontes_semear = s.add_subparsers(dest="fonte", required=True)
    fontes_semear.add_parser("avisos").add_argument("url")
    sp = fontes_semear.add_parser("sigpub")
    sp.add_argument("--associacao", required=True, help="ex.: amupe")
    sp.add_argument("--dia", required=True, help="AAAA-MM-DD")
    w = sub.add_parser("worker")
    w.add_argument("--ate-esvaziar", action="store_true")
    v = sub.add_parser("verificar")
    v.add_argument("execucao")
    v.add_argument("--saida", type=Path)
    d = sub.add_parser("demo")
    d.add_argument("--workers", type=int, default=4)
    d.add_argument("--falhas", default="{}")
    d.add_argument("--quantidade", type=int, default=1234)
    args = ap.parse_args(argv)

    config = Config.do_ambiente()
    if args.comando == "semear":
        parametros = {"url": args.url} if args.fonte == "avisos" else {"associacao": args.associacao, "dia": args.dia}
        asyncio.run(_semear(config, args.fonte, parametros))
        return 0
    if args.comando == "worker":
        asyncio.run(_worker(config, args.ate_esvaziar))
        return 0
    if args.comando == "verificar":
        return asyncio.run(_verificar(config, args.execucao, args.saida))
    return asyncio.run(_demo(config, args.workers, args.falhas, args.quantidade))


if __name__ == "__main__":
    sys.exit(main())
