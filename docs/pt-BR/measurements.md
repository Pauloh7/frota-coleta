[← README](../../README.pt-BR.md)

# Medições

## Medido em 20/12/2026

Windows 11, Docker Desktop 29.7.2, Python 3.12. Estas execuções usaram o commit
[`c76b4ea`](https://github.com/Pauloh7/scraping-fleet/commit/c76b4ea), antes de o código
passar para o inglês; os nomes de classes, situações e campos abaixo são os de agora.

**Diário da AMUPE, dia 17/12/2026** (execução `20261220T202624Z-5623`, de 17:26 a 19:37 em
Brasília; 3 workers em processos separados, 1 pedido por vez cada, Redis no Docker):

| | |
|---|---|
| Veredito | `ok`: 193 entidades, anunciado = listados = detalhados = 567, igual aos 567 códigos dos PDFs das 2 edições do dia (4246, com 562, e a extraordinária 4246a, com 5) |
| Tarefas concluídas | 766: 1 página de busca, 196 listagens, 567 matérias, 2 PDFs; nenhuma morta |
| Entidades com matéria no dia | 126 das 193; as outras 67 responderam com a mensagem exata de nenhuma matéria |
| Ritmo | 6 s entre pedidos na retomada final (62 min), com ao menos 2 respostas 429 perto do fim, que a frota absorveu pausando. Antes, a execução foi parada duas vezes por bloqueio do site e retomada do mesmo ponto, sem recomeçar |

Conferência por fora da frota, com os PDFs baixados à parte antes da coleta: os 567
códigos do `items.jsonl` são exatamente os do PDF da edição 4246 mais os da
extraordinária; a edição de cada item é a do PDF em que ele está; o título de cada uma
das 567 matérias aparece no PDF da sua edição; nenhum campo vazio.
O veredito inteiro está em [`examples/verdict_amupe_2026-12-17.json`](../../examples/verdict_amupe_2026-12-17.json)
(nomes dos campos convertidos para os de agora; os valores são os gravados).

A primeira tentativa do mesmo dia (execução `20261220T193143Z-6cc0`, abortada) mostrou
por que o veredito existe. Quatro listagens tinham matérias com edição
`4246a extraordinária`, um formato que o leitor ainda não conhecia. As quatro morreram
com `UnknownStructure`, em vez de virarem entidades com menos matérias. Com tarefa
morta, o veredito daria `incomplete`.

**Frota no compose** (16:14 em Brasília):
- 3 workers, 8 tarefas simultâneas cada, intervalo de 10 ms por domínio.
- Site com 1.234 avisos e falhas `{"rate_limit_rps": 80, "p_5xx": 0.05, "p_truncate": 0.2, "p_block": 0.03}`.

| | |
|---|---|
| Veredito | `ok`: anunciados = listados = detalhados = 1.234, nenhuma tarefa morta |
| Duração | cerca de 12 s (medido consultando o Redis a cada 2 s) |
| O que o site serviu (`/_state`) | 62 listagens completas, 22 listagens truncadas, 43 páginas de bloqueio, 66 respostas 503, 1.234 detalhes |
| O que o Prometheus contou, nas duas execuções da sessão | 2.657 respostas 200 e 66 respostas 5xx; 22 `IncompletePage` e 43 `Blocked`, os mesmos números do site |

Nenhuma resposta 429 nesse teste. Cada worker tem um IP próprio na rede do compose e
ficou abaixo do limite de 80 por segundo por IP. O 429 apareceu no `demo`, em que todos
os workers saem do mesmo IP: 4 workers, 400 avisos e
`{"rate_limit_rps": 150, "p_5xx": 0.1, "p_truncate": 0.3, "p_block": 0.05}`.
O site deu 37 respostas 429, 39 de 503, 17 bloqueios e 13 listagens truncadas, e o
veredito saiu `ok` com 400 de 400. A pausa do domínio depois de um 429 tem teste próprio
em [`tests/test_queue.py`](../../tests/test_queue.py).

**Layout trocado** (`demo`, 4 workers, 400 avisos, `{"layout_v2_from": 15}`):
- Veredito `incomplete`: 400 anunciados, 280 listados e detalhados.
- 6 tarefas mortas, as páginas 15 a 20, por `UnknownStructure: listing: 0 .list tables, expected 1`.

## A execução da imagem do README, 21/12/2026

No compose (Windows 11, 3 workers, 8 tarefas simultâneas cada, intervalo inicial de 10 ms por domínio):
execução `20261221T202017Z-2bcf`, 6.000 avisos, falhas
`{"p_5xx": 0.05, "p_truncate": 0.2, "p_block": 0.03, "rate_limit_rps": 30}`. A imagem é o painel do
Grafana das 17:20:00 às 17:23:22 (horário de Brasília).

- Primeiro veredito: `incomplete`, 6.000 anunciados e 5.980 listados e lidos, uma tarefa morta com
  `IncompletePage (after 5 attempts)`.
- Depois do `fleet requeue-dead`: `ok`, 6.000 de 6.000. O site contou 6.000 detalhes servidos ao todo,
  então nenhum foi pedido duas vezes.

Os dois vereditos: [`examples/requeue_dead_2026-12-21.json`](../../examples/requeue_dead_2026-12-21.json).
