"""Leitor do SIGPub contra páginas reais do diário da AMUPE, baixadas em 20/12/2026, e mutações delas.

Arquivos em tests/dados/sigpub/:
- pesquisar_amupe.html                 página de busca (filtro com as entidades)
- busca_44432_2026-12-17.html          busca de Arcoverde no dia 17/12/2026
- busca_paginada_p1.html, _ultima.html  Garanhuns em 17/12/2026: 27 matérias, 2 páginas
- busca_44432_2026-12-19_vazia.html    busca sem resultado
- materia_CDC8B7FF.html                uma matéria
- edicao_4246_p1-4.pdf                 as 4 primeiras páginas da edição 4246 (17/12/2026)
- busca_1280884_2026-12-17_p2.html     página com matéria da edição extraordinária 4246a
- materia_107A818E.html                matéria da edição extraordinária
- edicao_4246a_extraordinaria.pdf      a edição extraordinária inteira (12 páginas)
- paginada.json                        o que se sabe das páginas acima (entidade, total)
"""

from __future__ import annotations

import json
import re
from pathlib import Path

import pytest

from frota.fontes.base import EstruturaDesconhecida, Inconsistente, PaginaIncompleta
from frota.fontes.sigpub import (
    TEXTO_VAZIO,
    edicao_chave,
    ler_edicao,
    ler_entidades,
    ler_listagem,
    ler_materia,
    url_pesquisa,
)

DADOS = Path(__file__).parent / "dados" / "sigpub"
META = json.loads((DADOS / "paginada.json").read_text(encoding="utf-8"))


def ler(nome: str) -> str:
    return (DADOS / nome).read_text(encoding="utf-8")


def busca_arcoverde(html: str | None = None, pagina: int = 1):
    return ler_listagem(
        html if html is not None else ler("busca_44432_2026-12-17.html"),
        url_pesquisa("amupe", "44432", "2026-12-17", pagina),
        "amupe",
        "2026-12-17",
        "Município de Arcoverde",
    )


def busca_paginada(nome: str, pagina: int, html: str | None = None):
    return ler_listagem(
        html if html is not None else ler(nome),
        url_pesquisa("amupe", META["entidade_id"], META["dia"], pagina),
        "amupe",
        META["dia"],
        META["entidade"],
    )


def cartoes(html: str) -> list[str]:
    return re.findall(r'<li class="materia-card">.*?</li>', html, flags=re.DOTALL)


# Entidades


def test_entidades_da_amupe():
    entidades = ler_entidades(ler("pesquisar_amupe.html"))
    assert len(entidades) == 193
    assert entidades["44432"] == "Município de Arcoverde"
    assert "" not in entidades


def test_sem_filtro_de_entidade_e_erro():
    html = re.sub(r'<select id="busca_avancada_entidade".*?</select>', "", ler("pesquisar_amupe.html"), flags=re.DOTALL)
    with pytest.raises(EstruturaDesconhecida):
        ler_entidades(html)


# Listagem


def test_busca_de_um_dia():
    lista = busca_arcoverde()
    assert lista["total"] == len(lista["materias"]) == META["arcoverde_total"]
    codigos = [m["codigo"] for m in lista["materias"]]
    assert "CDC8B7FF" in codigos and "22B65B37" in codigos
    assert all(m["circulacao"] == "2026-12-17" and m["edicao"] == "4246" for m in lista["materias"])


def test_busca_paginada_primeira_e_ultima():
    p1 = busca_paginada("busca_paginada_p1.html", 1)
    ultima = busca_paginada("busca_paginada_ultima.html", META["paginas"])
    assert (p1["total"], p1["paginas"], len(p1["materias"])) == (META["total"], META["paginas"], 25)
    assert ultima["pagina"] == META["paginas"]
    assert len(ultima["materias"]) == META["total"] - 25 * (META["paginas"] - 1)


def test_pagina_diferente_da_pedida():
    with pytest.raises(Inconsistente):
        busca_paginada("busca_paginada_p1.html", 2)


@pytest.mark.parametrize("qual", [0, 12, -1], ids=["primeiro", "meio", "ultimo"])
def test_cartao_sumido_e_pagina_incompleta(qual):
    html = ler("busca_paginada_p1.html")
    html = html.replace(cartoes(html)[qual], "", 1)
    with pytest.raises(PaginaIncompleta):
        busca_paginada("", 1, html)


def test_cartao_com_outra_classe_nao_some():
    html = ler("busca_paginada_p1.html")
    c = cartoes(html)[3]
    html = html.replace(c, c.replace('class="materia-card"', 'class="materia-card-v2"'), 1)
    with pytest.raises(EstruturaDesconhecida):
        busca_paginada("", 1, html)


def test_cartao_sem_codigo():
    html = ler("busca_44432_2026-12-17.html")
    c = cartoes(html)[0]
    html = html.replace(c, re.sub(r"<code>[0-9A-F]{8}</code>", "<code></code>", c), 1)
    with pytest.raises(EstruturaDesconhecida):
        busca_arcoverde(html)


def test_cartao_de_outro_dia():
    html = ler("busca_44432_2026-12-17.html")
    c = cartoes(html)[0]
    html = html.replace(c, c.replace("17/12/2026", "16/12/2026"), 1)
    with pytest.raises(Inconsistente):
        busca_arcoverde(html)


def test_cartao_de_outra_entidade():
    html = ler("busca_44432_2026-12-17.html")
    c = cartoes(html)[0]
    html = html.replace(c, c.replace("Município de Arcoverde", "Município de Garanhuns"), 1)
    with pytest.raises(Inconsistente):
        busca_arcoverde(html)


def test_sem_resumo_e_erro():
    html = re.sub(r'<p class="busca-avancada__resumo">.*?</p>', "", ler("busca_44432_2026-12-17.html"), flags=re.DOTALL)
    with pytest.raises(EstruturaDesconhecida):
        busca_arcoverde(html)


def test_vazio_so_com_a_mensagem_exata():
    vazio = ler_listagem(
        ler("busca_44432_2026-12-19_vazia.html"),
        url_pesquisa("amupe", "44432", "2026-12-19", 1),
        "amupe",
        "2026-12-19",
        "Município de Arcoverde",
    )
    assert vazio["total"] == 0
    outra = ler("busca_44432_2026-12-19_vazia.html").replace("Nenhuma matéria encontrada", "Nenhuma matéria localizada")
    with pytest.raises(EstruturaDesconhecida):
        ler_listagem(outra, url_pesquisa("amupe", "44432", "2026-12-19", 1), "amupe", "2026-12-19", "x")


def test_frase_de_vazio_solta_nao_esconde_resultados():
    html = ler("busca_44432_2026-12-17.html").replace(
        "</form>", f'</form><p class="busca-avancada__aviso">{TEXTO_VAZIO}</p>', 1
    )
    assert busca_arcoverde(html)["total"] == META["arcoverde_total"]


# Matéria


def test_materia_real():
    m = ler_materia(ler("materia_CDC8B7FF.html"), "CDC8B7FF", "2026-12-17", "4246")
    assert m["entidade_documento"] == "MUNICÍPIO DE ARCOVERDE"
    assert "AVISO DE DISPENSA ELETRÔNICA Nº 078/2026" in m["texto"]


@pytest.mark.parametrize(
    "codigo,dia,edicao",
    [("AAAAAAAA", "2026-12-17", "4246"), ("CDC8B7FF", "2026-12-16", "4246"), ("CDC8B7FF", "2026-12-17", "4245")],
    ids=["outro_codigo", "outro_dia", "outra_edicao"],
)
def test_materia_que_nao_confere(codigo, dia, edicao):
    with pytest.raises(Inconsistente):
        ler_materia(ler("materia_CDC8B7FF.html"), codigo, dia, edicao)


def test_materia_com_corpo_vazio():
    html = re.sub(
        r'(<div id="materia"[^>]*>).*?(</div>\s*<footer)',
        r"\1</div>\n<footer",
        ler("materia_CDC8B7FF.html"),
        flags=re.DOTALL,
    )
    with pytest.raises(EstruturaDesconhecida):
        ler_materia(html, "CDC8B7FF", "2026-12-17", "4246")


def test_materia_sem_rodape():
    html = re.sub(r'<footer class="verificacao">.*?</footer>', "", ler("materia_CDC8B7FF.html"), flags=re.DOTALL)
    with pytest.raises(EstruturaDesconhecida):
        ler_materia(html, "CDC8B7FF", "2026-12-17", "4246")


# Edição em PDF


def test_edicao_pdf_real():
    codigos = ler_edicao((DADOS / "edicao_4246_p1-4.pdf").read_bytes(), "4246")
    assert codigos == [
        "075F810D", "1A8B75B9", "2B37F94F", "2C239EFE", "501CBE5E", "834D3E4E", "9E01F7F3", "BD95D7FF", "F298F6E3",
    ]  # fmt: skip


def test_edicao_de_outro_numero():
    with pytest.raises(Inconsistente):
        ler_edicao((DADOS / "edicao_4246_p1-4.pdf").read_bytes(), "4245")


def test_edicao_que_nao_e_pdf():
    with pytest.raises(EstruturaDesconhecida):
        ler_edicao(b"<html>erro</html>", "4246")


# Edição extraordinária (17/12/2026: 4246a, com 5 matérias)


def test_cartao_de_edicao_extraordinaria():
    nome = ler_entidades(ler("pesquisar_amupe.html"))["1280884"]
    lista = ler_listagem(
        ler("busca_1280884_2026-12-17_p2.html"),
        url_pesquisa("amupe", "1280884", "2026-12-17", 2),
        "amupe",
        "2026-12-17",
        nome,
    )
    extra = [m for m in lista["materias"] if m["codigo"] == "107A818E"]
    assert extra and extra[0]["edicao"] == "4246a extraordinária"
    assert edicao_chave(extra[0]["edicao"]) == "4246a"


@pytest.mark.parametrize("rotulo", ["4246 extraordinária", "4246b extra", "4246A extraordinária", "edição 4246"])
def test_rotulo_de_edicao_desconhecido_e_erro(rotulo):
    with pytest.raises(EstruturaDesconhecida):
        edicao_chave(rotulo)


def test_materia_de_edicao_extraordinaria():
    m = ler_materia(ler("materia_107A818E.html"), "107A818E", "2026-12-17", "4246a extraordinária")
    assert m["texto"]
    with pytest.raises(Inconsistente):
        ler_materia(ler("materia_107A818E.html"), "107A818E", "2026-12-17", "4246")


def test_edicao_extraordinaria_em_pdf():
    pdf = (DADOS / "edicao_4246a_extraordinaria.pdf").read_bytes()
    assert ler_edicao(pdf, "4246a") == ["107A818E", "18716C74", "7234D2A9", "DF583DD6", "FA3DA554"]
    with pytest.raises(Inconsistente):
        ler_edicao(pdf, "4246")  # o PDF extraordinário não passa pela edição normal
