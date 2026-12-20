"""Diários oficiais de associações de municípios na plataforma SIGPub (diariomunicipal.com.br).

Coleta as matérias de um dia, de todas as entidades (municípios, câmaras, consórcios) de
uma associação, e prova a completude por dois caminhos independentes:

1. Busca: a página de busca lista as entidades. Cada entidade é buscada no dia, e a
   busca anuncia o total ("Mostrando 1 a 25 de 83 matérias."). Os códigos lidos em todas
   as páginas da entidade têm que dar esse total.
2. Edição em PDF: cada matéria listada diz em que edição saiu. A edição inteira é baixada,
   e os códigos identificadores do PDF têm que ser exatamente os códigos da busca. Matéria
   no PDF e fora da busca (ou o contrário) deixa a execução `suspeito`.

Tarefas: `entidades` → `listagem` (por entidade e página) → `materia` (por código) e
`edicao` (uma por número de edição, baixada pela primeira matéria vista dela).

O que este leitor não cobre: uma edição inteira do dia em que nenhuma matéria aparece na
busca nunca é baixada, porque só se chega à edição por uma matéria dela.
"""

from __future__ import annotations

import io
import re
from datetime import date
from urllib.parse import parse_qs, urlencode, urlsplit

from parsel import Selector

from ..coletor import Resposta
from ..tarefas import Tarefa
from .base import Bloqueio, EstruturaDesconhecida, Inconsistente, Leitura, PaginaIncompleta

BASE = "https://www.diariomunicipal.com.br"
TEXTO_VAZIO = "Nenhuma matéria encontrada com esses filtros. Tente ampliar o período ou usar menos palavras na busca."
RE_RESUMO = re.compile(r"^Mostrando ([\d.]+) a ([\d.]+) de ([\d.]+) matérias?\.$")
RE_PAGINACAO = re.compile(r"^Página (\d+) de (\d+)$")
RE_CODIGO = re.compile(r"^[0-9A-F]{8}$")
RE_LINK_MATERIA = re.compile(r"^/(?P<assoc>[a-z0-9-]+)/materia/(?P<codigo>[0-9A-F]{8})$")
RE_DATA = re.compile(r"^(\d{2})/(\d{2})/(\d{4})$")
RE_CODIGO_PDF = re.compile(r"C[óo]digo Identificador:\s*([0-9A-F]{8})")
RE_EDICAO_PDF = re.compile(r"Nº\s*(\d+)([a-z]?)\b")
# Rótulos de edição vistos na busca (20/12/2026): "4246" e "4246a extraordinária".
RE_EDICAO = re.compile(r"^(\d+)(?:([a-z]) extraordinária)?$")


def edicao_chave(rotulo: str) -> str:
    """ "4246" → "4246"; "4246a extraordinária" → "4246a". Outro formato é erro."""
    m = RE_EDICAO.match(rotulo)
    if not m:
        raise EstruturaDesconhecida(f"edição fora do formato ({rotulo!r})")
    return m.group(1) + (m.group(2) or "")


def _limpo(texto: str | None) -> str:
    return " ".join((texto or "").split())


def _textos(sel: Selector, css: str) -> list[str]:
    return [_limpo(t) for t in sel.css(css).xpath("string()").getall()]


def _um(sel: Selector, css: str, oque: str, obrigatorio: bool = True) -> str | None:
    textos = _textos(sel, css)
    if len(textos) > 1:
        raise EstruturaDesconhecida(f"{oque}: {len(textos)} elementos, esperado 1")
    if not textos or not textos[0]:
        if obrigatorio:
            raise EstruturaDesconhecida(f"{oque}: ausente ou vazio")
        return None
    return textos[0]


def _data_br(texto: str, oque: str) -> str:
    m = RE_DATA.match(texto)
    if not m:
        raise EstruturaDesconhecida(f"{oque} fora do formato: {texto!r}")
    d, mes, a = (int(g) for g in m.groups())
    try:
        return date(a, mes, d).isoformat()
    except ValueError as e:
        raise EstruturaDesconhecida(f"{oque} inválida: {texto!r}") from e


def _dados_dl(dl: Selector) -> dict[str, str]:
    """Pares <dt>/<dd> de um <dl>, haja <div> em volta de cada par ou não."""
    rotulos = [_limpo(t) for t in dl.xpath(".//dt").xpath("string()").getall()]
    valores = [_limpo(t) for t in dl.xpath(".//dd").xpath("string()").getall()]
    if len(rotulos) != len(valores):
        raise EstruturaDesconhecida(f"<dl> com {len(rotulos)} <dt> e {len(valores)} <dd>")
    pares: dict[str, str] = {}
    for r, v in zip(rotulos, valores, strict=True):
        if r in pares:
            raise EstruturaDesconhecida(f"<dl> com o rótulo {r!r} repetido")
        pares[r] = v
    return pares


def url_pesquisa(assoc: str, entidade: str, dia: str, pagina: int) -> str:
    campos = {
        "busca_avancada[entidade]": entidade,
        "busca_avancada[texto]": "",
        "busca_avancada[titulo]": "",
        "busca_avancada[dataInicio]": dia,
        "busca_avancada[dataFim]": dia,
        "busca_avancada[ordenacao]": "antiga",
        "busca_avancada[pagina]": str(pagina),
    }
    return f"{BASE}/{assoc}/pesquisar?{urlencode(campos)}"


def _pagina_da_url(url: str) -> int:
    return int(parse_qs(urlsplit(url).query).get("busca_avancada[pagina]", ["1"])[0])


def ler_entidades(html: str) -> dict[str, str]:
    """id → nome das entidades no filtro da busca (sem a opção "Todos os municípios")."""
    sel = Selector(text=html)
    selects = sel.css("select#busca_avancada_entidade")
    if len(selects) != 1:
        raise EstruturaDesconhecida(f"busca: {len(selects)} filtros de entidade, esperado 1")
    entidades: dict[str, str] = {}
    for opcao in selects[0].css("option"):
        valor = opcao.attrib.get("value", "")
        nome = _limpo(opcao.xpath("string()").get())
        if valor == "":
            continue
        if not valor.isdigit() or not nome:
            raise EstruturaDesconhecida(f"busca: entidade fora do formato ({valor!r}, {nome!r})")
        if valor in entidades:
            raise Inconsistente(f"busca: entidade {valor} repetida no filtro")
        entidades[valor] = nome
    if not entidades:
        raise EstruturaDesconhecida("busca: o filtro de entidade não tem nenhuma entidade")
    return entidades


def ler_listagem(html: str, url: str, assoc: str, dia: str, entidade_nome: str) -> dict:
    """Lê uma página da busca de uma entidade num dia.

    Devolve {"total", "pagina", "paginas", "materias": [dados do cartão]}.
    """
    sel = Selector(text=html)
    resumo = _um(sel, "p.busca-avancada__resumo", "resumo", obrigatorio=False)
    pagina_pedida = _pagina_da_url(url)

    if resumo is None:
        # Sem resumo, só a mensagem exata de nenhuma matéria vale como zero, e sem lista na página.
        avisos = _textos(sel, "p.busca-avancada__aviso")
        if avisos == [TEXTO_VAZIO] and not sel.css("ul.lista-materias, li.materia-card"):
            if pagina_pedida != 1:
                raise Inconsistente(f"página {pagina_pedida} sem resultados, depois de a página 1 ter tido")
            return {"total": 0, "pagina": 1, "paginas": 1, "materias": []}
        if not sel.css("form#form-busca") and not sel.css("main, article"):
            raise Bloqueio("página sem o formulário de busca e sem conteúdo (possível bloqueio)")
        raise EstruturaDesconhecida(f"busca: sem resumo e sem a mensagem de nenhuma matéria ({avisos!r})")

    m = RE_RESUMO.match(resumo)
    if not m:
        raise EstruturaDesconhecida(f"busca: resumo fora do formato ({resumo!r})")
    inicio, fim, total = (int(g.replace(".", "")) for g in m.groups())
    if not (1 <= inicio <= fim <= total):
        raise Inconsistente(f"busca: faixa impossível ({resumo!r})")

    posicao = _um(sel, "p.paginacao__posicao", "paginação", obrigatorio=False)
    if posicao is None:
        # Sem paginação, a página tem que trazer tudo.
        if fim != total or inicio != 1:
            raise EstruturaDesconhecida(f"busca: sem paginação e a faixa não cobre tudo ({resumo!r})")
        pagina, paginas = 1, 1
    else:
        mp = RE_PAGINACAO.match(posicao)
        if not mp:
            raise EstruturaDesconhecida(f"busca: paginação fora do formato ({posicao!r})")
        pagina, paginas = int(mp.group(1)), int(mp.group(2))
    if pagina != pagina_pedida:
        raise Inconsistente(f"busca: pedi a página {pagina_pedida} e veio a {pagina}")

    listas = sel.css("ul.lista-materias")
    if len(listas) != 1:
        raise EstruturaDesconhecida(f"busca: {len(listas)} listas de matérias, esperado 1")
    cartoes = listas[0].xpath("./li")
    esperado = fim - inicio + 1
    if len(cartoes) != esperado:
        raise PaginaIncompleta(f"a busca diz {esperado} matérias ({inicio}–{fim}) e a página tem {len(cartoes)}")

    materias: list[dict] = []
    for n, cartao in enumerate(cartoes, start=1):
        if "materia-card" not in cartao.attrib.get("class", "").split():
            raise EstruturaDesconhecida(f"cartão {n}: classe {cartao.attrib.get('class')!r}")
        href = cartao.css("h2.materia-card__titulo a::attr(href)").get()
        m_link = RE_LINK_MATERIA.match(href or "")
        titulo = _um(cartao, "h2.materia-card__titulo", f"cartão {n}: título")
        entidade = _um(cartao, "span.materia-card__entidade", f"cartão {n}: entidade")
        orgao = _um(cartao, "span.materia-card__orgao", f"cartão {n}: órgão", obrigatorio=False)
        dls = cartao.css("dl.materia-card__dados")
        if not m_link or m_link.group("assoc") != assoc or len(dls) != 1:
            raise EstruturaDesconhecida(f"cartão {n}: link ou dados fora do formato ({href!r})")
        dados = _dados_dl(dls[0])
        codigo = dados.get("Código identificador", "")
        if not RE_CODIGO.match(codigo) or codigo != m_link.group("codigo"):
            raise EstruturaDesconhecida(f"cartão {n}: código {codigo!r} não confere com o link {href!r}")
        circulacao = _data_br(dados.get("Circulação", ""), f"cartão {n}: circulação")
        if circulacao != dia:
            raise Inconsistente(f"cartão {n} ({codigo}): circulação {circulacao}, a busca era do dia {dia}")
        if entidade != entidade_nome:
            raise Inconsistente(f"cartão {n} ({codigo}): entidade {entidade!r}, a busca era de {entidade_nome!r}")
        edicao = dados.get("Edição")
        if edicao is not None:
            try:
                edicao_chave(edicao)
            except EstruturaDesconhecida as e:
                raise EstruturaDesconhecida(f"cartão {n} ({codigo}): {e.motivo}") from e
        materias.append(
            {
                "codigo": codigo,
                "titulo": titulo,
                "entidade": entidade,
                "orgao": orgao,
                "circulacao": circulacao,
                "edicao": edicao,
            }
        )

    codigos = [m["codigo"] for m in materias]
    if len(set(codigos)) != len(codigos):
        raise Inconsistente("busca: a mesma página listou uma matéria duas vezes")
    return {"total": total, "pagina": pagina, "paginas": paginas, "materias": materias}


def ler_materia(html: str, codigo: str, dia: str, edicao: str | None) -> dict:
    sel = Selector(text=html)
    artigos = sel.css("article.documento")
    if len(artigos) != 1:
        if not sel.css("main, form"):
            raise Bloqueio("página sem o documento e sem conteúdo (possível bloqueio)")
        raise EstruturaDesconhecida(f"matéria {codigo}: {len(artigos)} documentos na página, esperado 1")
    doc = artigos[0]
    entidade = _um(doc, "h1.documento__entidade", f"matéria {codigo}: entidade")
    corpo = doc.css("div#materia")
    if len(corpo) != 1:
        raise EstruturaDesconhecida(f"matéria {codigo}: {len(corpo)} corpos, esperado 1")
    texto = _limpo(corpo[0].xpath("string()").get())
    if not texto:
        raise EstruturaDesconhecida(f"matéria {codigo}: corpo vazio")
    rodapes = doc.css("footer.verificacao dl.verificacao__dados")
    if len(rodapes) != 1:
        raise EstruturaDesconhecida(f"matéria {codigo}: rodapé de verificação ausente")
    dados = _dados_dl(rodapes[0])
    if dados.get("Código identificador") != codigo:
        raise Inconsistente(f"matéria {codigo}: o rodapé diz {dados.get('Código identificador')!r}")
    publicada = _data_br(dados.get("Publicada em", ""), f"matéria {codigo}: publicada em")
    if publicada != dia:
        raise Inconsistente(f"matéria {codigo}: publicada em {publicada}, a busca era do dia {dia}")
    # A busca mostra "4246a extraordinária"; o rodapé da matéria, só "4246a".
    esperada = edicao_chave(edicao) if edicao is not None else None
    if dados.get("Edição") != esperada:
        raise Inconsistente(f"matéria {codigo}: edição {dados.get('Edição')!r} na página e {edicao!r} na busca")
    return {"codigo": codigo, "entidade_documento": entidade, "publicada_em": publicada, "texto": texto}


def ler_edicao(pdf: bytes, numero: str) -> list[str]:
    """Códigos identificadores de todas as matérias da edição em PDF. `numero` é a chave ("4246", "4246a")."""
    if not pdf.startswith(b"%PDF"):
        raise EstruturaDesconhecida(f"edição {numero}: a resposta não é um PDF")
    from pypdf import PdfReader  # import aqui: só os workers que leem PDF precisam

    leitor = PdfReader(io.BytesIO(pdf))
    paginas = [p.extract_text() or "" for p in leitor.pages]
    if not paginas or not paginas[0]:
        raise EstruturaDesconhecida(f"edição {numero}: PDF sem texto na primeira página")
    cabecalho = paginas[0].split("\n", 1)[0]
    m = RE_EDICAO_PDF.search(cabecalho)
    if not m:
        raise EstruturaDesconhecida(f"edição {numero}: número da edição não está no cabeçalho ({cabecalho!r})")
    if m.group(1) + m.group(2) != numero:
        raise Inconsistente(f"pedi a edição {numero} e o PDF é a {m.group(1) + m.group(2)}")
    codigos = RE_CODIGO_PDF.findall("\n".join(paginas))
    if not codigos:
        raise EstruturaDesconhecida(f"edição {numero}: nenhum código identificador no PDF")
    return sorted(set(codigos))


class FonteSigpub:
    nome = "sigpub"

    def semear(self, execucao: str, **parametros: str) -> list[Tarefa]:
        assoc, dia = parametros["associacao"], parametros["dia"]
        date.fromisoformat(dia)
        return [
            Tarefa(
                execucao=execucao,
                fonte=self.nome,
                tipo="entidades",
                url=f"{BASE}/{assoc}/pesquisar",
                dados={"associacao": assoc, "dia": dia},
            )
        ]

    def ler(self, tarefa: Tarefa, resposta: Resposta) -> Leitura:
        d = tarefa.dados
        assoc, dia = d["associacao"], d["dia"]
        nova = lambda tipo, url, **extra: Tarefa(
            execucao=tarefa.execucao,
            fonte=self.nome,
            tipo=tipo,
            url=url,
            dados={"associacao": assoc, "dia": dia, **extra},
        )

        if tarefa.tipo == "entidades":
            entidades = ler_entidades(resposta.texto)
            return Leitura(
                grupos_esperados=list(entidades),
                novas=[
                    nova("listagem", url_pesquisa(assoc, eid, dia, 1), entidade_id=eid, entidade=nome)
                    for eid, nome in entidades.items()
                ],
            )

        if tarefa.tipo == "listagem":
            lista = ler_listagem(resposta.texto, tarefa.url, assoc, dia, d["entidade"])
            eid = d["entidade_id"]
            leitura = Leitura(
                anuncios={eid: lista["total"]},
                listados={m["codigo"]: eid for m in lista["materias"]},
            )
            for m in lista["materias"]:
                leitura.novas.append(
                    nova("materia", f"{BASE}/{assoc}/materia/{m['codigo']}", entidade_id=eid, cartao=m)
                )
                if m["edicao"]:
                    numero = edicao_chave(m["edicao"])
                    leitura.conferencias_esperadas.append(numero)
                    leitura.novas.append(
                        nova("edicao", f"{BASE}/{assoc}/download/edicao/{m['codigo']}", numero=numero, chave=numero)
                    )
            if lista["pagina"] == 1:
                leitura.novas += [
                    nova("listagem", url_pesquisa(assoc, eid, dia, p), entidade_id=eid, entidade=d["entidade"])
                    for p in range(2, lista["paginas"] + 1)
                ]
            return leitura

        if tarefa.tipo == "materia":
            cartao = d["cartao"]
            pagina = ler_materia(resposta.texto, cartao["codigo"], dia, cartao["edicao"])
            item = {
                "id": cartao["codigo"],
                "associacao": assoc,
                "entidade_id": d["entidade_id"],
                **cartao,
                "entidade_documento": pagina["entidade_documento"],
                "texto": pagina["texto"],
                "url": tarefa.url,
            }
            item.pop("codigo")
            return Leitura(itens=[item])

        if tarefa.tipo == "edicao":
            codigos = ler_edicao(resposta.conteudo, d["numero"])
            return Leitura(conferencia=codigos, conferencias_lidas=[d["numero"]])

        raise EstruturaDesconhecida(f"tipo de tarefa desconhecido: {tarefa.tipo}")
