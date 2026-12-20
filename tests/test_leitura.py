"""Leitor do Portal de Avisos contra o HTML que o próprio site gera, e contra mutações dele.

Nenhuma mutação pode sair como página lida com menos avisos do que ela diz ter.
"""

from __future__ import annotations

import re

import pytest

from alvo.app import BLOQUEIO_HTML, detalhe_html, gerar_avisos, listagem_html, pagina_html
from frota.fontes.avisos import (
    TEXTO_BLOQUEIO,
    TEXTO_VAZIO,
    Bloqueio,
    EstruturaDesconhecida,
    Inconsistente,
    PaginaIncompleta,
    ler_detalhe,
    ler_listagem,
)

AVISOS = gerar_avisos(130, semente=7)
URL = "http://alvo/avisos?pagina=2"


def pagina2() -> str:
    return listagem_html(AVISOS, 2, len(AVISOS), v2=False, truncar=False)


def linhas_de_dados(html: str) -> list[str]:
    return re.findall(r'<tr class="aviso".*?</tr>', html)


def test_listagem_real_lida_inteira():
    lista = ler_listagem(pagina2(), URL)
    assert (lista.total, lista.pagina, lista.paginas) == (130, 2, 7)
    assert [i for i, _ in lista.itens] == [a["id"] for a in AVISOS[20:40]]
    assert lista.itens[0][1] == f"http://alvo/avisos/{AVISOS[20]['id']}"


def test_ultima_pagina_com_menos_linhas_e_valida():
    lista = ler_listagem(listagem_html(AVISOS, 7, 130, False, False), "http://alvo/avisos?pagina=7")
    assert len(lista.itens) == 10


def test_com_tbody_le_igual():
    html = pagina2().replace("</th></tr>", "</th></tr><tbody>", 1).replace("</table>", "</tbody></table>")
    assert len(ler_listagem(html, URL).itens) == 20


@pytest.mark.parametrize("qual", [0, 9, 19], ids=["primeira", "meio", "ultima"])
def test_linha_sumida_e_pagina_incompleta(qual):
    html = pagina2()
    html = html.replace(linhas_de_dados(html)[qual], "", 1)
    with pytest.raises(PaginaIncompleta):
        ler_listagem(html, URL)


def test_site_truncado_e_detectado():
    html = listagem_html(AVISOS, 2, 130, v2=False, truncar=True)
    with pytest.raises(PaginaIncompleta):
        ler_listagem(html, URL)


def test_td_virou_th_numa_linha_nao_some_calado():
    html = pagina2()
    linha = linhas_de_dados(html)[5]
    html = html.replace(linha, linha.replace("<td", "<th").replace("</td>", "</th>"), 1)
    with pytest.raises((PaginaIncompleta, EstruturaDesconhecida)):
        ler_listagem(html, URL)


def test_layout_v2_e_estrutura_desconhecida():
    html = listagem_html(AVISOS, 2, 130, v2=True, truncar=False)
    with pytest.raises(EstruturaDesconhecida):
        ler_listagem(html, URL)


def test_sem_resumo_e_estrutura_desconhecida():
    html = re.sub(r'<p class="resumo">.*?</p>', "", pagina2())
    with pytest.raises(EstruturaDesconhecida):
        ler_listagem(html, URL)


def test_link_quebrado_numa_linha():
    html = pagina2()
    linha = linhas_de_dados(html)[3]
    html = html.replace(linha, re.sub(r'href="/avisos/\d+"', 'href="/avisos/x"', linha), 1)
    with pytest.raises(EstruturaDesconhecida):
        ler_listagem(html, URL)


def test_totais_diferentes_na_mesma_pagina():
    html = pagina2().replace("130 avisos encontrados", "131 avisos encontrados")
    with pytest.raises(Inconsistente):
        ler_listagem(html, URL)


def test_pagina_diferente_da_pedida():
    with pytest.raises(Inconsistente):
        ler_listagem(pagina2(), "http://alvo/avisos?pagina=3")


def test_vazio_so_com_a_mensagem_exata():
    vazio = listagem_html([], 1, 0, False, False)
    assert ler_listagem(vazio, "http://alvo/avisos").total == 0
    with pytest.raises(EstruturaDesconhecida):
        ler_listagem(pagina_html("Avisos", '<p class="vazio">Nenhum aviso.</p>'), "http://alvo/avisos")
    with pytest.raises(EstruturaDesconhecida):
        ler_listagem(pagina_html("Avisos", ""), "http://alvo/avisos")


def test_frase_de_vazio_solta_nao_esconde_os_resultados():
    html = pagina2().replace("</main>", f'<p class="vazio">{TEXTO_VAZIO}</p></main>')
    assert len(ler_listagem(html, URL).itens) == 20


def test_vazio_com_tabela_na_pagina_e_erro():
    html = pagina_html("Avisos", f'<p class="vazio">{TEXTO_VAZIO}</p><table><tr><td>x</td></tr></table>')
    with pytest.raises(EstruturaDesconhecida):
        ler_listagem(html, "http://alvo/avisos")


def test_bloqueio_reconhecido_so_sem_resultado():
    with pytest.raises(Bloqueio):
        ler_listagem(BLOQUEIO_HTML, URL)
    html = pagina2().replace("</main>", f'<form id="desafio"><p class="desafio">{TEXTO_BLOQUEIO}</p></form></main>')
    assert len(ler_listagem(html, URL).itens) == 20


# Detalhe


def detalhe(a=None) -> str:
    return detalhe_html(a or AVISOS[0])


def test_detalhe_real():
    a = AVISOS[0]
    item = ler_detalhe(detalhe(), a["id"])
    assert item["numero"] == a["numero"]
    assert item["data_publicacao"] == a["data_publicacao"]
    assert item["valor"] == f"{float(a['valor']):.2f}"


@pytest.mark.parametrize("campo", ["numero", "titulo", "orgao", "data_publicacao", "valor"])
def test_detalhe_campo_vazio_e_erro(campo):
    html = re.sub(rf'(<dd class="{campo}">).*?(</dd>)', r"\1\2", detalhe())
    with pytest.raises(EstruturaDesconhecida):
        ler_detalhe(html, AVISOS[0]["id"])


@pytest.mark.parametrize("campo", ["numero", "titulo", "orgao", "data_publicacao", "valor"])
def test_detalhe_campo_ausente_e_erro(campo):
    html = re.sub(rf'<dt>[^<]*</dt><dd class="{campo}">.*?</dd>', "", detalhe())
    with pytest.raises(EstruturaDesconhecida):
        ler_detalhe(html, AVISOS[0]["id"])


@pytest.mark.parametrize("valor", ["R$ 12,5", "R$ 1234,56", "12,50", "R$ 1.234"])
def test_detalhe_valor_fora_do_formato(valor):
    html = re.sub(r'(<dd class="valor">).*?(</dd>)', rf"\g<1>{valor}\2", detalhe())
    with pytest.raises(EstruturaDesconhecida):
        ler_detalhe(html, AVISOS[0]["id"])


def test_detalhe_data_impossivel():
    html = re.sub(r'(<dd class="data_publicacao">).*?(</dd>)', r"\g<1>31/02/2026\2", detalhe())
    with pytest.raises(EstruturaDesconhecida):
        ler_detalhe(html, AVISOS[0]["id"])


def test_detalhe_de_outro_aviso():
    with pytest.raises(Inconsistente):
        ler_detalhe(detalhe(), "999999")


def test_detalhe_bloqueio_e_sem_estrutura():
    with pytest.raises(Bloqueio):
        ler_detalhe(BLOQUEIO_HTML, "1")
    with pytest.raises(EstruturaDesconhecida):
        ler_detalhe(pagina_html("x", "<p>Aviso inexistente.</p>"), "1")
