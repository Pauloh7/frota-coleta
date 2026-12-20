"""Site-alvo local: um portal de avisos fictício com falhas que dá para ligar e desligar.

Serve de banco de testes para a frota. Nada aqui imita um site real.

Páginas:
- GET /avisos?pagina=N   listagem, 20 avisos por página, com "N avisos encontrados"
                         e "Exibindo A–B de N"
- GET /avisos/{id}       detalhe de um aviso
- GET /_falhas           falhas ligadas agora
- PUT /_falhas           troca as falhas (JSON com os campos de Falhas)
- GET /_estado           quantas respostas de cada tipo o site deu

Falhas (todas desligadas por padrão):
- limite_rps            mais que isso por segundo, por cliente, recebe 429 com Retry-After
- retry_after           False: o 429 vem sem Retry-After (como o Apache do diariomunicipal.com.br)
- castigo_s             quem passa do limite fica esse tempo recebendo 429 em tudo
- prob_5xx              probabilidade de responder 503
- prob_truncar          probabilidade de a listagem sair sem a última linha, sem aviso
- prob_bloqueio         probabilidade de responder 200 com uma página de "confirme que é humano"
- layout_v2_desde       a partir desta página a listagem troca as classes do HTML
- latencia_ms           atraso fixo em cada resposta
"""

from __future__ import annotations

import asyncio
import os
import random
import time
from collections import Counter, defaultdict, deque
from datetime import date, timedelta
from decimal import Decimal
from html import escape

from fastapi import FastAPI, Request
from fastapi.responses import HTMLResponse, JSONResponse, Response
from pydantic import BaseModel, Field

TAMANHO_PAGINA = 20


class Falhas(BaseModel):
    limite_rps: float | None = Field(default=None, gt=0)
    retry_after: bool = True
    castigo_s: float = Field(default=0.0, ge=0)
    prob_5xx: float = Field(default=0.0, ge=0, le=1)
    prob_truncar: float = Field(default=0.0, ge=0, le=1)
    prob_bloqueio: float = Field(default=0.0, ge=0, le=1)
    layout_v2_desde: int | None = Field(default=None, ge=1)
    latencia_ms: int = Field(default=0, ge=0)


ORGAOS = [
    "Secretaria de Obras",
    "Secretaria de Saúde",
    "Secretaria de Educação",
    "Departamento de Água e Esgoto",
    "Secretaria de Administração",
]
OBJETOS = [
    "Aquisição de material de escritório",
    "Contratação de serviço de limpeza",
    "Reforma de unidade básica de saúde",
    "Fornecimento de merenda escolar",
    "Manutenção de rede de esgoto",
    "Locação de veículos",
]


def gerar_avisos(quantidade: int, semente: int) -> list[dict]:
    rng = random.Random(semente)
    inicio = date(2026, 1, 2)
    avisos = []
    for i in range(1, quantidade + 1):
        centavos = rng.randint(100_00, 5_000_000_00)
        avisos.append(
            {
                "id": str(i),
                "numero": f"AV-2026-{i:05d}",
                "titulo": f"{rng.choice(OBJETOS)} ({i})",
                "orgao": rng.choice(ORGAOS),
                "data_publicacao": (inicio + timedelta(days=rng.randint(0, 340))).isoformat(),
                "valor": str(Decimal(centavos) / 100),
            }
        )
    # Mais recentes primeiro, como costuma ser nos portais.
    avisos.sort(key=lambda a: (a["data_publicacao"], int(a["id"])), reverse=True)
    return avisos


def formatar_inteiro(n: int) -> str:
    return f"{n:,}".replace(",", ".")


def formatar_reais(valor: str) -> str:
    inteiro, _, centavos = f"{Decimal(valor):.2f}".partition(".")
    return f"R$ {formatar_inteiro(int(inteiro))},{centavos}"


def formatar_data(iso: str) -> str:
    a, m, d = iso.split("-")
    return f"{d}/{m}/{a}"


def pagina_html(titulo: str, corpo: str) -> str:
    return (
        '<!DOCTYPE html><html lang="pt-BR"><head><meta charset="utf-8">'
        f"<title>{escape(titulo)}</title></head><body>"
        "<header><h1>Portal de Avisos (fictício)</h1></header>"
        f"<main>{corpo}</main></body></html>"
    )


def listagem_html(avisos: list[dict], pagina: int, total: int, v2: bool, truncar: bool) -> str:
    paginas = max(1, -(-total // TAMANHO_PAGINA))
    inicio = (pagina - 1) * TAMANHO_PAGINA
    fatia = avisos[inicio : inicio + TAMANHO_PAGINA]
    if total == 0:
        return pagina_html("Avisos", '<p class="vazio">Nenhum aviso encontrado.</p>')

    faixa = f"Exibindo {inicio + 1}–{inicio + len(fatia)} de {formatar_inteiro(total)}"
    if truncar and fatia:
        fatia = fatia[:-1]  # some uma linha, a faixa continua dizendo que são todas

    cls_tabela, cls_linha = ("resultados", "item") if v2 else ("lista", "aviso")
    linhas = "".join(
        f'<tr class="{cls_linha}" data-id="{a["id"]}">'
        f'<td class="numero"><a href="/avisos/{a["id"]}">{a["numero"]}</a></td>'
        f'<td class="titulo">{escape(a["titulo"])}</td>'
        f'<td class="data">{formatar_data(a["data_publicacao"])}</td>'
        "</tr>"
        for a in fatia
    )
    navegacao = f'<span class="paginacao">Página {pagina} de {paginas}</span>'
    if pagina < paginas:
        navegacao += f' <a class="proxima" href="/avisos?pagina={pagina + 1}">Próxima</a>'
    corpo = (
        f'<p class="resumo">{formatar_inteiro(total)} avisos encontrados</p>'
        f'<p class="faixa">{faixa}</p>'
        f'<table class="{cls_tabela}"><tr><th>Número</th><th>Objeto</th><th>Publicação</th></tr>'
        f"{linhas}</table><nav>{navegacao}</nav>"
    )
    return pagina_html(f"Avisos — página {pagina}", corpo)


def detalhe_html(a: dict) -> str:
    campos = [
        ("numero", "Número", a["numero"]),
        ("titulo", "Objeto", escape(a["titulo"])),
        ("orgao", "Órgão", escape(a["orgao"])),
        ("data_publicacao", "Publicação", formatar_data(a["data_publicacao"])),
        ("valor", "Valor estimado", formatar_reais(a["valor"])),
    ]
    itens = "".join(f'<dt>{rotulo}</dt><dd class="{cls}">{valor}</dd>' for cls, rotulo, valor in campos)
    return pagina_html(a["numero"], f'<dl class="aviso" data-id="{a["id"]}">{itens}</dl>')


BLOQUEIO_HTML = pagina_html(
    "Verificação",
    '<form id="desafio"><p class="desafio">Confirme que você não é um robô para continuar.</p>'
    "<button>Continuar</button></form>",
)


def criar_app(quantidade: int | None = None, semente: int | None = None, falhas: Falhas | None = None) -> FastAPI:
    quantidade = int(os.environ.get("ALVO_QUANTIDADE", "1234")) if quantidade is None else quantidade
    semente = int(os.environ.get("ALVO_SEMENTE", "7")) if semente is None else semente
    avisos = gerar_avisos(quantidade, semente)
    por_id = {a["id"]: a for a in avisos}

    app = FastAPI(title="Portal de Avisos (fictício)")
    app.state.falhas = falhas or Falhas.model_validate_json(os.environ.get("ALVO_FALHAS", "{}"))
    app.state.contagem = Counter()
    app.state.rng = random.Random(semente + 1)
    janelas: dict[str, deque] = defaultdict(deque)
    castigados: dict[str, float] = {}

    def sorteio(prob: float) -> bool:
        return prob > 0 and app.state.rng.random() < prob

    async def falha_comum(request: Request) -> Response | None:
        f: Falhas = app.state.falhas
        if f.latencia_ms:
            await asyncio.sleep(f.latencia_ms / 1000)
        if f.limite_rps:
            agora = time.monotonic()
            cliente = request.client.host if request.client else "?"
            janela = janelas[cliente]
            while janela and agora - janela[0] > 1.0:
                janela.popleft()
            if len(janela) >= f.limite_rps or agora < castigados.get(cliente, 0.0):
                if len(janela) >= f.limite_rps and f.castigo_s:
                    castigados[cliente] = agora + f.castigo_s
                app.state.contagem["429"] += 1
                cabecalhos = {"Retry-After": "1"} if f.retry_after else {}
                return Response("Muitas requisições", status_code=429, headers=cabecalhos)
            janela.append(agora)
        if sorteio(f.prob_5xx):
            app.state.contagem["503"] += 1
            return Response("Serviço indisponível", status_code=503)
        if sorteio(f.prob_bloqueio):
            app.state.contagem["bloqueio"] += 1
            return HTMLResponse(BLOQUEIO_HTML)
        return None

    @app.get("/avisos", response_class=HTMLResponse)
    async def listagem(request: Request, pagina: int = 1):
        if (r := await falha_comum(request)) is not None:
            return r
        paginas = max(1, -(-len(avisos) // TAMANHO_PAGINA))
        if pagina < 1 or pagina > paginas:
            app.state.contagem["404"] += 1
            return HTMLResponse(pagina_html("Não encontrado", "<p>Página inexistente.</p>"), status_code=404)
        f: Falhas = app.state.falhas
        v2 = f.layout_v2_desde is not None and pagina >= f.layout_v2_desde
        truncar = sorteio(f.prob_truncar)
        app.state.contagem["listagem_truncada" if truncar else "listagem"] += 1
        return HTMLResponse(listagem_html(avisos, pagina, len(avisos), v2, truncar))

    @app.get("/avisos/{id_aviso}", response_class=HTMLResponse)
    async def detalhe(request: Request, id_aviso: str):
        if (r := await falha_comum(request)) is not None:
            return r
        a = por_id.get(id_aviso)
        if a is None:
            app.state.contagem["404"] += 1
            return HTMLResponse(pagina_html("Não encontrado", "<p>Aviso inexistente.</p>"), status_code=404)
        app.state.contagem["detalhe"] += 1
        return HTMLResponse(detalhe_html(a))

    @app.get("/_falhas")
    async def ver_falhas():
        return app.state.falhas

    @app.put("/_falhas")
    async def trocar_falhas(novas: Falhas):
        app.state.falhas = novas
        return novas

    @app.get("/_estado")
    async def estado():
        return JSONResponse({"avisos": len(avisos), "respostas": dict(app.state.contagem)})

    return app


app = criar_app()
