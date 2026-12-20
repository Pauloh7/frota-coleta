"""Fontes que a frota sabe ler, pelo nome que vai em `Tarefa.fonte`."""

from .avisos import FonteAvisos
from .base import Fonte
from .sigpub import FonteSigpub

FONTES: dict[str, Fonte] = {f.nome: f for f in (FonteAvisos(), FonteSigpub())}
