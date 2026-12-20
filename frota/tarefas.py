"""O que circula na fila: uma tarefa é uma URL a baixar, de uma execução, para uma fonte."""

from __future__ import annotations

from typing import Any

from pydantic import BaseModel, Field


class Tarefa(BaseModel):
    execucao: str
    fonte: str = "avisos"
    tipo: str
    url: str
    dados: dict[str, Any] = Field(default_factory=dict)
    tentativas: int = 0
    adiamentos: int = 0  # reagendada por 429: não conta como tentativa
    ultima_falha: str | None = None

    def chave(self) -> str:
        """Identidade da tarefa dentro da execução, usada para não publicar a mesma coisa duas vezes.

        Por padrão é a URL. A fonte pode dar outra em `dados["chave"]` quando URLs diferentes
        levam ao mesmo conteúdo (por exemplo, a edição do diário baixada por qualquer matéria dela).
        """
        return f"{self.fonte}:{self.tipo}:{self.dados.get('chave', self.url)}"
