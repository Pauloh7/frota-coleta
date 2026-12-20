"""O contrato entre a frota e uma fonte.

A fonte não fala com o Redis nem com a fila. Ela recebe a tarefa e a resposta e devolve
uma `Leitura`: o que viu, o que coletar a seguir e o que o site anunciou. Ou levanta uma
`FalhaLeitura`, se não conseguiu ler a página por inteiro. É a frota que grava, publica e
decide o veredito.

Como a prova de completude se monta a partir das leituras:
- `grupos_esperados`: o que precisa ter um total anunciado (todas as entidades do diário,
  ou o único grupo do site-alvo);
- `anuncios`: o total que o site anunciou para um grupo. Se duas páginas anunciarem totais
  diferentes para o mesmo grupo, é conflito;
- `listados`: id → grupo, cada item visto numa listagem;
- `itens`: o registro completo de cada item (o detalhe);
- `conferencias_esperadas` e `conferencia`: uma segunda fonte, independente da listagem
  (a edição em PDF, por exemplo), com os ids que ela traz. O conjunto tem que ser igual ao
  dos listados.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any, Protocol

from ..coletor import Resposta
from ..tarefas import Tarefa


class FalhaLeitura(Exception):
    """A página não pôde ser lida por inteiro. `transitoria` diz se vale tentar de novo."""

    transitoria = False

    def __init__(self, motivo: str):
        super().__init__(motivo)
        self.motivo = motivo


class EstruturaDesconhecida(FalhaLeitura):
    """O layout não é o que o leitor conhece. Tentar de novo não resolve."""


class Inconsistente(FalhaLeitura):
    """A página contradiz a si mesma ou a requisição (outro total, outra página, outro id)."""


class PaginaIncompleta(FalhaLeitura):
    """A página diz ter N linhas e trouxe menos (ou mais). Pode ser falha passageira."""

    transitoria = True


class Bloqueio(FalhaLeitura):
    """O site respondeu com a página de verificação em vez do conteúdo."""

    transitoria = True


@dataclass
class Leitura:
    novas: list[Tarefa] = field(default_factory=list)
    grupos_esperados: list[str] = field(default_factory=list)
    anuncios: dict[str, int] = field(default_factory=dict)
    listados: dict[str, str] = field(default_factory=dict)
    itens: list[dict[str, Any]] = field(default_factory=list)
    conferencias_esperadas: list[str] = field(default_factory=list)
    conferencias_lidas: list[str] = field(default_factory=list)
    conferencia: list[str] = field(default_factory=list)


class Fonte(Protocol):
    nome: str

    def semear(self, execucao: str, **parametros: str) -> list[Tarefa]: ...

    def ler(self, tarefa: Tarefa, resposta: Resposta) -> Leitura: ...
