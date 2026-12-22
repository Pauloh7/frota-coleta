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

## Mais workers, 22/12/2026

![Requisições por segundo com 1, 2, 4 e 8 workers: com 32 sites vai de 106 a 257 com 32 vagas por worker e de 35 a 91 com 8; com um site fica em 19.](../img/scale.pt-BR.svg)

Só o site-alvo recebeu pedidos, nunca um site real. O [`scripts/scale.py`](../../scripts/scale.py) o sobe com 32
nomes, então a frota mantém 32 ritmos de no máximo 20 requisições por segundo cada, e toda resposta leva
200 ms. Uma vaga é uma das tarefas que o worker faz ao mesmo tempo (`FLEET_CONCURRENCY`). Windows 11, Ryzen 5
3600 (6 núcleos), Docker Desktop, tudo nessa máquina só. Cada número é a mediana de 3 repetições, e a rodada só
vale se o veredito de todos os sites for `ok`. Todas as rodadas:
[`examples/scale_2026-12-22.json`](../../examples/scale_2026-12-22.json).

| Workers | 32 sites, 8 vagas | 32 sites, 32 vagas | 1 site, 8 vagas |
|---:|---:|---:|---:|
| 1 | 35,0 | 105,6 | 19,1 |
| 2 | 66,2 | 157,8 | |
| 4 | 77,6 | 191,7 | |
| 8 | 90,6 | 257,1 | 19,2 |

- **Um site não fica mais rápido com mais workers.** 8 workers fizeram as mesmas 19 requisições por segundo
  que 1: o limite de 20 é do site.
- **Vários sites ficam, mas não na mesma proporção.** De 1 para 8 workers: 2,6 vezes com 8 vagas, 2,4 com 32.
- **O que segura é a espera pela vez.** As vagas passaram de 4% a 9% do tempo nisso com 1 worker e 8 vagas, e
  de 62% a 65% com 8 workers. Os 20 avisos de uma listagem entram juntos na fila, então várias vagas pegam
  tarefas do mesmo site e esperam umas pelas outras. O Redis usou no máximo 0,67 de um núcleo, e os 8 workers
  juntos, 4,7 núcleos das 12 threads.
- **O teste achou um defeito.** Com 32 vagas, 1 worker parava em 48 requisições por segundo: o cliente HTTP abria
  no máximo 10 conexões, qualquer que fosse o `FLEET_CONCURRENCY`. Com uma conexão por vaga ele faz 106. As
  rodadas de antes da correção estão no mesmo arquivo, com `"connections": 10`.

As rodadas duram de 6 a 38 s. Com 32 vagas e 8 workers as três repetições variam mais: 237, 257 e 315.

```
docker compose -f infra/scale.yml build
python scripts/scale.py --workers 1 2 4 8 --slots 32 --notices 20
```
