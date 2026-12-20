"""Leitura do Portal de Avisos (o site-alvo local).

Regra geral: só o que foi reconhecido por inteiro vira dado. Página sem a estrutura
esperada é erro, nunca "zero avisos"; listagem com menos linhas do que a própria página
diz ter é erro; campo vazio é erro.

A ordem importa: primeiro procura a estrutura de resultado. Só se ela não estiver na
página é que procura a página de bloqueio ou a mensagem de "nenhum aviso", e as duas são
reconhecidas pelo elemento e pelo texto inteiro, não por uma frase solta no HTML.
"""

from __future__ import annotations

import re
from dataclasses import dataclass
from datetime import date
from decimal import Decimal
from urllib.parse import parse_qs, urljoin, urlsplit

from parsel import Selector

from ..coletor import Resposta
from ..tarefas import Tarefa
from .base import Bloqueio, EstruturaDesconhecida, FalhaLeitura, Inconsistente, Leitura, PaginaIncompleta

__all__ = ["Bloqueio", "EstruturaDesconhecida", "FalhaLeitura", "FonteAvisos", "Inconsistente", "PaginaIncompleta"]

GRUPO = "avisos"

TEXTO_VAZIO = "Nenhum aviso encontrado."
TEXTO_BLOQUEIO = "Confirme que você não é um robô para continuar."

RE_RESUMO = re.compile(r"^([\d.]+) avisos? encontrados?$")
RE_FAIXA = re.compile(r"^Exibindo ([\d.]+)–([\d.]+) de ([\d.]+)$")
RE_PAGINACAO = re.compile(r"^Página (\d+) de (\d+)$")
RE_LINK = re.compile(r"^/avisos/(\d+)$")
RE_NUMERO = re.compile(r"^AV-\d{4}-\d{5}$")
RE_DATA = re.compile(r"^(\d{2})/(\d{2})/(\d{4})$")
RE_REAIS = re.compile(r"^R\$ (\d{1,3}(?:\.\d{3})*),(\d{2})$")


@dataclass
class Listagem:
    total: int
    pagina: int
    paginas: int
    itens: list[tuple[str, str]]  # (id do aviso, URL do detalhe)


def _inteiro(texto: str) -> int:
    return int(texto.replace(".", ""))


def _texto(sel: Selector, css: str) -> list[str]:
    return [" ".join(t.split()) for t in sel.css(css).xpath("string()").getall()]


def _um(sel: Selector, css: str, oque: str) -> str | None:
    """Texto do elemento, se houver exatamente um; mais de um é erro."""
    textos = _texto(sel, css)
    if len(textos) > 1:
        raise EstruturaDesconhecida(f"{oque}: {len(textos)} elementos, esperado 1")
    return textos[0] if textos else None


def _sem_resultado(sel: Selector, onde: str) -> FalhaLeitura:
    """A estrutura de resultado não está na página: bloqueio reconhecido ou layout desconhecido."""
    if _texto(sel, "form#desafio p.desafio") == [TEXTO_BLOQUEIO]:
        return Bloqueio("página de verificação no lugar do conteúdo")
    return EstruturaDesconhecida(f"{onde}: estrutura de resultado não encontrada")


def pagina_pedida(url: str) -> int:
    valores = parse_qs(urlsplit(url).query).get("pagina", ["1"])
    return int(valores[0])


def url_pagina(url_listagem: str, pagina: int) -> str:
    partes = urlsplit(url_listagem)
    return f"{partes.scheme}://{partes.netloc}{partes.path}?pagina={pagina}"


def ler_listagem(html: str, url: str) -> Listagem:
    sel = Selector(text=html)
    resumo = _um(sel, "p.resumo", "resumo")

    if resumo is None:
        # Sem resumo: só aceita a mensagem exata de nenhum aviso, e sem tabela na página.
        if _texto(sel, "p.vazio") == [TEXTO_VAZIO] and not sel.css("table"):
            return Listagem(total=0, pagina=pagina_pedida(url), paginas=1, itens=[])
        raise _sem_resultado(sel, "listagem")

    m_resumo = RE_RESUMO.match(resumo)
    m_faixa = RE_FAIXA.match(_um(sel, "p.faixa", "faixa") or "")
    m_pag = RE_PAGINACAO.match(_um(sel, "span.paginacao", "paginação") or "")
    if not (m_resumo and m_faixa and m_pag):
        raise EstruturaDesconhecida(f"listagem: resumo/faixa/paginação fora do formato ({resumo!r})")

    total = _inteiro(m_resumo.group(1))
    inicio, fim, total_faixa = (_inteiro(g) for g in m_faixa.groups())
    pagina, paginas = int(m_pag.group(1)), int(m_pag.group(2))
    if total_faixa != total:
        raise Inconsistente(f"total do resumo ({total}) difere do total da faixa ({total_faixa})")
    if pagina != pagina_pedida(url):
        raise Inconsistente(f"pedi a página {pagina_pedida(url)} e veio a {pagina}")
    if not (1 <= inicio <= fim <= total):
        raise Inconsistente(f"faixa impossível: {inicio}–{fim} de {total}")

    tabelas = sel.xpath("//table[contains(concat(' ', normalize-space(@class), ' '), ' lista ')]")
    if len(tabelas) != 1:
        raise EstruturaDesconhecida(f"listagem: {len(tabelas)} tabelas .lista, esperado 1")

    # Linhas de dados = linhas com <td>, haja <tbody> ou não. O cabeçalho só tem <th>.
    linhas = tabelas[0].xpath(".//tr[td]")
    esperado = fim - inicio + 1
    if len(linhas) != esperado:
        raise PaginaIncompleta(f"a página diz {esperado} avisos ({inicio}–{fim}) e tem {len(linhas)} linhas")

    itens: list[tuple[str, str]] = []
    for n, linha in enumerate(linhas, start=1):
        href = linha.css("td.numero a::attr(href)").get()
        numero = " ".join(linha.css("td.numero a").xpath("string()").get("").split())
        m_link = RE_LINK.match(href or "")
        if not m_link or not RE_NUMERO.match(numero):
            raise EstruturaDesconhecida(f"linha {n}: link ou número fora do formato ({href!r}, {numero!r})")
        itens.append((m_link.group(1), urljoin(url, href)))

    ids = [i for i, _ in itens]
    if len(set(ids)) != len(ids):
        raise Inconsistente("a mesma página listou um aviso duas vezes")
    return Listagem(total=total, pagina=pagina, paginas=paginas, itens=itens)


CAMPOS_DETALHE = ("numero", "titulo", "orgao", "data_publicacao", "valor")


def ler_detalhe(html: str, id_esperado: str) -> dict[str, str]:
    sel = Selector(text=html)
    blocos = sel.css("dl.aviso")
    if not blocos:
        raise _sem_resultado(sel, "detalhe")
    if len(blocos) != 1:
        raise EstruturaDesconhecida(f"detalhe: {len(blocos)} blocos dl.aviso, esperado 1")
    bloco = blocos[0]
    if bloco.attrib.get("data-id") != id_esperado:
        raise Inconsistente(f"pedi o aviso {id_esperado} e veio o {bloco.attrib.get('data-id')!r}")

    brutos: dict[str, str] = {}
    for campo in CAMPOS_DETALHE:
        textos = _texto(bloco, f"dd.{campo}")
        if len(textos) != 1 or not textos[0]:
            raise EstruturaDesconhecida(f"detalhe {id_esperado}: campo {campo} ausente, vazio ou repetido")
        brutos[campo] = textos[0]

    if not RE_NUMERO.match(brutos["numero"]):
        raise EstruturaDesconhecida(f"detalhe {id_esperado}: número fora do formato ({brutos['numero']!r})")
    m_data = RE_DATA.match(brutos["data_publicacao"])
    if not m_data:
        raise EstruturaDesconhecida(f"detalhe {id_esperado}: data fora do formato ({brutos['data_publicacao']!r})")
    d, m, a = (int(g) for g in m_data.groups())
    try:
        data_iso = date(a, m, d).isoformat()
    except ValueError as e:
        raise EstruturaDesconhecida(f"detalhe {id_esperado}: data inválida ({brutos['data_publicacao']!r})") from e
    m_valor = RE_REAIS.match(brutos["valor"])
    if not m_valor:
        raise EstruturaDesconhecida(f"detalhe {id_esperado}: valor fora do formato ({brutos['valor']!r})")
    valor = Decimal(f"{m_valor.group(1).replace('.', '')}.{m_valor.group(2)}")

    return {
        "id": id_esperado,
        "numero": brutos["numero"],
        "titulo": brutos["titulo"],
        "orgao": brutos["orgao"],
        "data_publicacao": data_iso,
        "valor": f"{valor:.2f}",
    }


class FonteAvisos:
    """O Portal de Avisos do site-alvo: um grupo só, listagem paginada e um detalhe por aviso."""

    nome = "avisos"

    def semear(self, execucao: str, **parametros: str) -> list[Tarefa]:
        return [Tarefa(execucao=execucao, fonte=self.nome, tipo="listagem", url=parametros["url"])]

    def ler(self, tarefa: Tarefa, resposta: Resposta) -> Leitura:
        if tarefa.tipo == "detalhe":
            item = ler_detalhe(resposta.texto, tarefa.url.rstrip("/").rsplit("/", 1)[-1])
            return Leitura(itens=[item])

        listagem = ler_listagem(resposta.texto, tarefa.url)
        leitura = Leitura(
            anuncios={GRUPO: listagem.total},
            listados={i: GRUPO for i, _ in listagem.itens},
            novas=[
                Tarefa(execucao=tarefa.execucao, fonte=self.nome, tipo="detalhe", url=url) for _, url in listagem.itens
            ],
        )
        if listagem.pagina == 1:
            leitura.grupos_esperados = [GRUPO]
            leitura.novas += [
                Tarefa(execucao=tarefa.execucao, fonte=self.nome, tipo="listagem", url=url_pagina(tarefa.url, p))
                for p in range(2, listagem.paginas + 1)
            ]
        return leitura
