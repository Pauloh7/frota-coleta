# scraping-fleet

[![CI](https://github.com/Pauloh7/scraping-fleet/actions/workflows/ci.yml/badge.svg?branch=main)](https://github.com/Pauloh7/scraping-fleet/actions/workflows/ci.yml)
[![Coleta diária](https://github.com/Pauloh7/scraping-fleet/actions/workflows/daily.yml/badge.svg)](https://github.com/Pauloh7/scraping-fleet/actions/workflows/daily.yml)

[English](README.md) · **Português**

Coleta distribuída que prova que deu certo. Vários workers dividem uma fila em Redis
Streams e respeitam um ritmo por domínio que vale para a frota inteira. Tentam de novo o
que é passageiro e desistem do que não é. Cada execução termina com um veredito que só
diz `ok` quando contagens independentes batem.

Roda contra duas fontes:
- **Diário Oficial dos Municípios de Pernambuco** (plataforma SIGPub, da AMUPE): todas as
  matérias de um dia, de 193 entidades, conferidas contra os PDFs das edições do dia;
- um **site-alvo local**, em que dá para ligar de propósito as falhas que um site real só
  tem de vez em quando.

Escalar um coletor costuma piorar a falha silenciosa: com 20 workers, uma página
truncada ou um layout novo some no meio de milhares de requisições bem-sucedidas. Aqui,
cada página só vira dado se foi lida por inteiro, e o que não foi fica registrado com o
motivo.

O código, os nomes e as mensagens estão em inglês. Os textos que o leitor procura no
diário ("Mostrando 1 a 25 de…", "Nenhuma matéria encontrada…", "extraordinária") ficam em
português, porque são os do site.

## Como funciona

```
                 ┌─────────────── Redis ───────────────┐
 seed ──▶        │ fleet:tasks (stream, grupo fleet)   │ ◀── XREADGROUP / XAUTOCLAIM
                 │ fleet:scheduled (zset: próxima vez) │
                 │ fleet:pace:{domínio} (SET NX PX)    │
                 │ fleet:run:{id}:*  (estado)          │
                 └─────────────────────────────────────┘
                        ▲          ▲          ▲
                     worker     worker     worker  ── /metrics ──▶ Prometheus ──▶ Grafana
                        │          │          │
                        └──────────┴──────────┴──▶ site (curl_cffi, impressão TLS de Chrome)
```

- **Fila** ([`fleet/queue.py`](fleet/queue.py)): a tarefa só sai do stream (`XACK` +
  `XDEL`) quando termina, com sucesso ou morta. Então `XLEN` é o trabalho que falta de
  verdade, e é o número que um autoscaler pode ler. O worker renova a reserva da
  tarefa que está rodando, então uma tarefa lenta continua com o dono; a de um worker que
  morreu vai para outro com `XAUTOCLAIM` depois do prazo de reserva. O que precisa
  acontecer de uma vez só (devolver ao stream uma tarefa agendada, renovar só a reserva que
  ainda é sua, reenfileirar, limpar) é um script Lua.
- **Novas tentativas** ([`fleet/worker.py`](fleet/worker.py)): rede, 5xx, página
  incompleta e bloqueio voltam com espera exponencial e sorteio, até
  `FLEET_MAX_ATTEMPTS`. Layout desconhecido, página que se contradiz e 404 de algo que a
  própria listagem mostrou morrem na hora: tentar de novo não resolve, e alguém precisa
  olhar. Um 429 é do site, não da tarefa: a tarefa é adiada sem gastar tentativa, até
  `FLEET_MAX_DEFERRALS`. Uma exceção do próprio código conta como tentativa e termina como
  tarefa morta, com a exceção no motivo. A tarefa que derruba todo worker que a pega é
  abandonada depois de `FLEET_MAX_DELIVERIES` entregas.
- **Desligamento**: ao receber SIGTERM, o worker não pega nada novo, tem
  `FLEET_SHUTDOWN_GRACE_S` para terminar o que está fazendo e devolve o resto à fila na hora,
  sem gastar tentativa. Assim, tirar workers não custa trabalho.
- **Ritmo** ([`fleet/pacing.py`](fleet/pacing.py)): antes de cada requisição o worker
  precisa pegar a chave `fleet:pace:{domínio}` com `SET NX PX`. Só um consegue por
  intervalo, somando todos os workers. O intervalo se ajusta sozinho (AIMD):
  - dobra no primeiro 429 de uma sequência e cai 2% a cada resposta boa;
  - nunca fica abaixo de um piso, que é 1,5 vez o intervalo em que veio o último 429;
  - o que foi aprendido só é esquecido depois de uma hora sem pedidos;
  - a rajada de 429 dos pedidos que já estavam em voo conta uma vez só.

  Com `Retry-After`, a frota toda espera esse prazo. Sem ele, a pausa começa em
  `FLEET_PAUSE_429_S` (30 s por padrão) e dobra a cada 429 seguido. Veja abaixo por que
  isso existe.
- **Fontes** ([`fleet/sources/`](fleet/sources/)): cada fonte diz como semear uma
  execução e como ler cada tipo de tarefa. A leitura devolve as tarefas novas, os totais
  que a página anunciou por grupo, os ids listados, os itens e, se houver, uma
  conferência independente.
- **Leitura do site-alvo** ([`fleet/sources/notices.py`](fleet/sources/notices.py)):
  - A listagem diz "Showing 41–60 of 1,234". Se vierem menos linhas, é `IncompletePage`, nunca uma página com 19 avisos.
  - As linhas são lidas com ou sem `<tbody>`.
  - Estrutura ausente é `UnknownStructure`, nunca "zero avisos".
  - A página de bloqueio e a mensagem de "nenhum aviso" só são reconhecidas pelo elemento e pelo texto inteiro, e só quando a estrutura de resultado não está na página.
  - Campo vazio, data impossível e valor fora do formato são erro.
- **Veredito** ([`fleet/state.py`](fleet/state.py)):

| Situação | Quando |
|---|---|
| `ok` | em cada grupo, total anunciado = ids distintos listados; detalhes lidos = listados; se a fonte tem conferência, os ids dela = os listados; nenhuma tarefa morta |
| `confirmed_empty` | o site disse, com a mensagem exata, que não há nada |
| `incomplete` | as contagens não batem ou alguma tarefa morreu (o veredito lista quais e por quê) |
| `suspect` | o site anunciou totais diferentes para o mesmo grupo, ou a conferência independente tem ids que a listagem não tem (ou o contrário) |
| `error` | a primeira página nunca foi lida |
| `running` | ainda há tarefas abertas |

## Fonte real: Diário Oficial dos Municípios de Pernambuco

[`fleet/sources/sigpub.py`](fleet/sources/sigpub.py) coleta todas as matérias de um dia
do diário da AMUPE (<https://www.diariomunicipal.com.br/amupe/>), publicado na plataforma
SIGPub. Em 20/12/2026, o `robots.txt` do site tinha só `Disallow:` vazio, sem nenhuma
restrição.

```
python -m fleet seed sigpub --association amupe --day 2026-12-17
```

Tarefas, na ordem em que uma publica a outra:

1. **`entities`**: a página de busca, cujo filtro lista as entidades (193 em 20/12/2026:
   municípios, câmaras, consórcios, a própria AMUPE).
2. **`listing`**: a busca de cada entidade no dia, página por página. A busca anuncia o
   total ("Mostrando 1 a 25 de 27 matérias."), e a página tem que trazer exatamente a
   faixa anunciada. Cada cartão tem que ter código de 8 dígitos hexadecimais igual ao do
   link, a data do dia pedido, a entidade pedida e uma edição em formato conhecido.
   Uma entidade sem matéria só vale como zero com a mensagem exata do site, e sem
   nenhuma lista na página.
3. **`article`**: a página de cada matéria. O rodapé de verificação tem que repetir o
   código, a data e a edição, e o corpo não pode estar vazio.
4. **`edition`**: o PDF de cada edição que alguma matéria citou, uma vez por edição. Os
   códigos identificadores do PDF são a conferência independente.

O veredito só sai `ok` se três coisas baterem com o PDF:
- a soma dos totais que a busca anunciou por entidade;
- os códigos lidos nas listagens;
- os códigos das matérias baixadas.

Uma matéria que está no PDF e não apareceu em nenhuma busca, por exemplo de uma entidade
que não está no filtro, deixa a execução `suspect`. O mesmo vale para o contrário.

### O site limita por volume, e responde 429 sem prazo

Na primeira coleta (20/12/2026, 16:31), a frota fazia até 2 pedidos por segundo, com 12
em voo. O Apache do site começou a responder 429, sem `Retry-After`. O código de então
pausava 1 s nesse caso e voltava a pedir. Resultado: 956 respostas 429 para 486 boas, e
um castigo que continuou valendo por cerca de 30 minutos depois de a frota parar,
mesmo com um pedido a cada 5 minutos. Daí as regras do ritmo descritas acima:
- 429 sem prazo pausa a frota toda, e a pausa dobra a cada 429 seguido (na coleta real
  ela começou em 60 s, com `FLEET_PAUSE_429_S=60`);
- só o primeiro 429 da sequência mexe no ritmo: os seguintes chegam a qualquer
  velocidade enquanto o castigo dura;
- o piso impede que a frota volte a acelerar até o mesmo limite;
- 429 não gasta tentativa da tarefa.

A segunda coleta fazia 0,65 pedido por segundo, medido no primeiro minuto. Ela levou o
primeiro 429 antes de completar 10 minutos, com no máximo 283 respostas boas até ali, e
o castigo voltou. Daí a hipótese de um limite por volume numa janela mais longa, e não
por segundo. Ela não foi verificada: o site não publica a regra.

Um pedido a cada 6 s ainda levou 429 nos dois dias coletados: 17/12/2026 (linha "Ritmo" da
[tabela abaixo](#medido-em-20122026)) e 18/12/2026, cujo último veio 58 minutos depois do início,
pelas [leituras do ritmo no Redis](examples/pace_amupe_2026-12-18.md). Nas mesmas leituras, o piso
aprendido com os 429 some uma hora depois, com a execução ainda em andamento: o `record_ok` só o
renovava quando o valor mudava. Agora toda resposta o renova, e o intervalo mínimo deste site é de
10 s. Um dia inteiro a 10 s: ainda não verificado.

## O site-alvo

[`target_site/app.py`](target_site/app.py) é um quadro de avisos fictício, gerado a
partir de uma semente. Nele dá para ligar de propósito as falhas que um site real só tem
de vez em quando, para provar de forma repetível que a frota pega cada uma, sem forçar o
site de ninguém:

| Falha | O que o site faz |
|---|---|
| `rate_limit_rps` | acima disso por segundo, por cliente, responde 429 com `Retry-After` |
| `retry_after` | `false`: o 429 vem sem `Retry-After` |
| `penalty_s` | quem passa do limite recebe 429 em tudo por esse tempo |
| `p_5xx` | responde 503 |
| `p_truncate` | a listagem sai sem a última linha, e a faixa continua dizendo que estão todas |
| `p_block` | responde 200 com uma página de "confirme que você não é um robô" |
| `layout_v2_from` | a partir dessa página, a listagem troca as classes do HTML |
| `latency_ms` | atraso fixo |

Liga e desliga em tempo de execução: `PUT /_faults` com o JSON. `GET /_state` diz
quantas respostas de cada tipo o site deu, para comparar com o que a frota contou.

## Rodar

**Num processo só, sem Docker** (Redis em memória com fakeredis, site-alvo numa thread):

```
python -m venv .venv && .venv/Scripts/pip install -e ".[dev]"
.venv/Scripts/python -m fleet demo --workers 4 --faults '{"p_5xx": 0.1, "p_truncate": 0.3}'
.venv/Scripts/python -m pytest
```

**Frota de verdade** (Redis, site-alvo, 3 workers em processos separados, Prometheus e Grafana):

```
docker compose up -d --build
curl -X PUT localhost:8001/_faults -H "content-type: application/json" -d '{"p_5xx": 0.05, "p_truncate": 0.2}'
docker compose run --rm --no-deps worker python -m fleet seed notices http://target:8001/notices
docker compose run --rm --no-deps worker python -m fleet verify <execucao> --out items.jsonl
```

Use `--no-deps` no `run`. Sem ele, o compose recria o site-alvo como dependência, e as
falhas ligadas com `PUT` se perdem. O painel fica em <http://localhost:3001/d/fleet>, e o
Prometheus em <http://localhost:9090>. Para mudar o número de workers:
`WORKERS=6 docker compose up -d`.

`fleet verify` sai com código 0 só para `ok` e `confirmed_empty`, então dá para usar como
trava num pipeline.

Quando uma execução termina `incomplete` e a causa é corrigida (um leitor atualizado para o
layout novo, por exemplo), só as tarefas mortas rodam de novo, e o veredito é calculado
sobre a execução inteira:

```
docker compose run --rm --no-deps worker python -m fleet requeue-dead <execução> --only UnknownStructure
```

Semear uma execução apaga do Redis as já terminadas que foram semeadas ou reenfileiradas há
mais de 7 dias (`FLEET_RUN_TTL_S`). Grave no banco (abaixo) ou exporte com `verify --out` o que
quiser guardar.

## Execuções terminadas num banco de dados

O Redis guarda as execuções em andamento. O [`fleet/storage.py`](fleet/storage.py) guarda as
terminadas em MySQL, com SQLAlchemy e migrações do Alembic:

```
docker compose run --rm --no-deps worker python -m fleet migrate
docker compose run --rm --no-deps worker python -m fleet store
```

- **`store`** pega todas as execuções terminadas que estão no Redis, ou as que você indicar. O
  veredito é sempre gravado; os itens, só se o veredito for bom e a quantidade bater com ele.
  Assim, meio dia de coleta nunca se mistura com o resto, e a execução ruim fica registrada.
  Uma execução corrigida com `requeue-dead` pode ser gravada de novo.
- **`runs`, `items`, `run_items`**: `items` tem uma linha por versão de um item. Coletá-lo de
  novo só acrescenta linha se o conteúdo mudou, e `run_items` diz que versões cada execução
  viu. Dá para remontar qualquer execução antiga como ela foi.
- **`seed-missing`** torna a coleta incremental. Semeia só os dias de um intervalo que o banco
  não tem com veredito bom e que não têm execução no Redis, do mais recente para o mais
  antigo, um dia por chamada, a não ser que `--limit` diga outra coisa. Um dia confirmado sem
  diário conta como feito.

```
python -m fleet seed-missing sigpub --association amupe --since 2026-12-01
```

As 567 matérias de 17/12/2026 (2,3 milhões de caracteres de texto) foram gravadas no MySQL 8.4
em 0,5 s e voltaram idênticas (21/12/2026). Uma cópia dessa execução com uma matéria alterada
acrescentou uma linha em `items`. As entidades com mais matérias no dia:

```sql
SELECT items.data->>'$.entity' AS entity, COUNT(*) AS articles
FROM run_items
JOIN items ON items.id = run_items.item_id
WHERE run_items.run_id = '20261220T202624Z-5623'
GROUP BY entity
ORDER BY articles DESC, entity
LIMIT 5;
```

| entity | articles |
|---|---|
| Município de Goiana | 31 |
| Município de Igarassu | 31 |
| Município de Garanhuns | 27 |
| Município de Itaíba | 22 |
| Município de Carpina | 20 |

## Coletado todo dia

O workflow [Daily collection](.github/workflows/daily.yml) coleta no GitHub Actions o diário do dia
anterior, e mais um dia enquanto faltar algum. O
[branch `data`](https://github.com/Pauloh7/scraping-fleet/tree/data) mostra o resultado dia a dia,
inclusive as execuções ruins.

```
python -m fleet daily sigpub --association amupe --since 2026-12-17 --limit 2 --max-minutes 300
python -m fleet history sigpub --association amupe --since 2026-12-17
```

- **Um dia por vez** ([`fleet/daily.py`](fleet/daily.py)): cada um vai da semeadura ao banco antes
  de o próximo começar. Se o tempo acaba, perde-se o dia em andamento, não os anteriores.
- **As tarefas mortas ganham mais uma rodada** no fim do dia, quando a falha passageira do site já
  passou. A que não era passageira morre de novo depois de um ou poucos pedidos.
- **Um dia ruim é tentado de novo** nas chamadas seguintes, até `--max-tries` execuções (3). Depois
  disso ele fica na página como não provado, para alguém olhar. O workflow fica vermelho quando um
  dia que ele pegou não termina com veredito bom.
- **O ritmo é da fonte**: no máximo um pedido a cada 10 s neste site, seja qual for a configuração
  do worker que pegar a tarefa.
- **Ali só ficam os vereditos** (`--verdicts-only`). As matérias são públicas, mas citam pessoas: 39
  das 567 de 17/12/2026 trazem um CPF completo. Para guardá-las, rode com o seu próprio banco.

Medido em 21/12/2026, no Windows, com o `daily` iniciado à mão: o diário de 18/12/2026 em 149 minutos,
começando com um pedido a cada 6 s. Veredito `ok`, com anunciado = listado = detalhado = 606, igual aos
606 códigos dos PDFs das 2 edições do dia, nenhuma tarefa morta e nenhuma matéria guardada. O
veredito, os horários e as contagens de linhas do banco estão em
[`examples/verdict_amupe_2026-12-18.json`](examples/verdict_amupe_2026-12-18.json). Uma coleta inteira
no GitHub Actions: ainda não verificada, o workflow só roda depois de entrar no `main`.

## No Kubernetes, escalando com a fila

[`k8s/`](k8s/) roda a frota com o [KEDA](https://keda.sh) decidindo quantos workers existem:
nenhum sem trabalho, um para cada 50 tarefas que faltam, no máximo 8. Com Docker, `kubectl` e
[kind](https://kind.sigs.k8s.io):

```
kind create cluster
docker build -t scraping-fleet:local . && kind load docker-image scraping-fleet:local
kubectl apply --server-side -f https://github.com/kedacore/keda/releases/download/v2.21.2/keda-2.21.2.yaml
kubectl -n keda wait --for=condition=Available deployment --all --timeout=180s
kubectl apply -k k8s
k8s/smoke.sh
```

O [`k8s/smoke.sh`](k8s/smoke.sh) semeia uma execução com zero workers e exige mais de um em
algum momento, veredito `ok` e zero de novo no fim. O [`k8s/fleet.sh`](k8s/fleet.sh) roda
qualquer comando da frota dentro do cluster: `k8s/fleet.sh verify <execução>`.

A escala depende de duas coisas:
- **Dois gatilhos, não um.** O `XLEN` conta as tarefas que esperam e as que estão em
  andamento, mas não as que aguardam a hora de tentar de novo, que ficam em
  `fleet:scheduled`. Só um worker as devolve à fila. Escalando só pelo `XLEN`, uma execução em
  que todas as últimas tarefas estão aguardando (um 429 com pausa longa, por exemplo) vai a
  zero workers e nunca termina. Um segundo gatilho conta essas tarefas.
- **Mais workers não passam do ritmo que o site aceita.** O ritmo é por domínio, para a frota
  inteira. Eles ajudam quando o tempo vai para respostas lentas ou para a leitura, não quando
  o ritmo é o limite, como no diário da AMUPE.

Medido em 21/12/2026 num k3s 1.34.1 de um nó no Docker (Windows 11), KEDA 2.21.2: 1.234
avisos, 500 ms por resposta, 4 tarefas por vez em cada worker e falhas
`{"p_5xx": 0.05, "p_truncate": 0.2, "p_block": 0.03}`. Toda execução que terminou deu `ok`, com
1.234 de 1.234.

| | |
|---|---|
| De 0 a 8 workers (1 aos 2 s, 5 aos 18 s, 8 aos 33 s) | 52 s, e de volta a zero 25 s depois |
| O mesmo com `maxReplicaCount: 1` | 189 s |
| 6 pods de worker apagados durante a execução | `ok`; o site serviu cada um dos 1.234 detalhes uma vez só |
| Só uma tarefa agendada para dali a 45 s, com os dois gatilhos | o worker esperou por ela e a execução terminou, em 93 s |
| O mesmo só com o gatilho do `XLEN` | zero workers; a tarefa continuava parada aos 100 s, quando o teste acabou |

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
O veredito inteiro está em [`examples/verdict_amupe_2026-12-17.json`](examples/verdict_amupe_2026-12-17.json)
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
em [`tests/test_queue.py`](tests/test_queue.py).

**Layout trocado** (`demo`, 4 workers, 400 avisos, `{"layout_v2_from": 15}`):
- Veredito `incomplete`: 400 anunciados, 280 listados e detalhados.
- 6 tarefas mortas, as páginas 15 a 20, por `UnknownStructure: listing: 0 .list tables, expected 1`.

## Testes

`pytest -n 4`: 137 testes, que levam cerca de 20 s (21/12/2026). Usam um Redis em memória.
Com `TEST_REDIS_URL`, os de fila e os de ponta a ponta rodam contra um servidor de verdade,
cujo banco é **apagado** antes de cada teste. O [CI](.github/workflows/ci.yml) faz os dois, e
também sobe a frota no compose com falhas ligadas e num cluster kind com KEDA, e exige
veredito `ok` nos dois.

- **Leitura do site-alvo** ([`tests/test_notices.py`](tests/test_notices.py)): o HTML que
  o próprio site gera e mutações dele. Primeira, uma do meio e última linha removidas;
  `td` trocado por `th`; com e sem `<tbody>`; classe da tabela trocada; resumo ausente;
  link quebrado; totais que se contradizem; frase de "nenhum aviso" e formulário de
  bloqueio soltos numa página com resultados; cada campo do detalhe vazio e ausente;
  valor e data fora do formato. Nenhuma mutação sai como página lida com menos avisos.
- **Fila e ritmo** ([`tests/test_queue.py`](tests/test_queue.py)): não publicar a mesma
  URL duas vezes; tarefa reagendada só volta depois da espera; tarefa de worker morto
  volta para outro; reserva renovada não, e renovar nunca toma a tarefa de volta; workers
  que devolvem tarefas agendadas ao mesmo tempo não as duplicam; tarefa reenfileirada volta
  inteira, com a contagem zerada; concluir a mesma tarefa duas vezes não estraga a contagem; o ritmo
  vale entre workers; 429 pausa o domínio; 429 seguidos alongam a pausa sem mexer no
  ritmo; a rajada de 429 conta uma vez; o piso aprendido, mantido enquanto há pedidos; sem 429, o intervalo volta ao
  mínimo.
- **SIGPub** ([`tests/test_sigpub.py`](tests/test_sigpub.py)): páginas reais do diário da
  AMUPE, baixadas em 20/12/2026 (busca, listagem de um dia, listagem de duas páginas,
  busca vazia, matérias, o PDF extraordinário inteiro e 4 páginas do normal), e mutações
  delas: primeiro, meio e último cartão removidos; cartão com outra classe; código
  vazio; outro dia; outra entidade; resumo ausente; mensagem de vazio com outro texto e
  solta numa página com resultados; corpo e rodapé da matéria ausentes; edição, dia e
  código que não conferem; rótulos de edição desconhecidos.
- **SIGPub, a cadeia inteira** ([`tests/test_sigpub_end_to_end.py`](tests/test_sigpub_end_to_end.py)):
  a frota coleta um dia sem rede, a partir das páginas de busca gravadas: 193 entidades, 30
  matérias e a edição. As páginas das matérias e o PDF são derivados do que foi gravado,
  como o arquivo explica. Termina `ok` com um pedido por página. Um código só no PDF, ou
  ausente dele, é `suspect`. Um cartão a menos na página 2, um 404 na página 2, uma entidade
  fora do ar e a mensagem de vazio com outro texto nunca terminam `ok`.
- **Banco de dados** ([`tests/test_storage.py`](tests/test_storage.py)), em SQLite aqui e em
  MySQL com `TEST_DATABASE_URL`, cujas tabelas da frota são **apagadas**: as migrações criam
  exatamente os modelos; a execução coletada volta idêntica, e gravá-la de novo não acrescenta
  nada; item alterado ganha versão nova e a execução antiga mantém a dela; contagem errada e
  falha no meio não deixam nada para trás; quatro gravações ao mesmo tempo dão certo; execução
  incompleta não tem itens até ser corrigida; só os dias que faltam são semeados.
- **Coleta diária** ([`tests/test_daily.py`](tests/test_daily.py)), sem rede: só os dias que
  faltam, um depois do outro; a falha passageira ganha outra rodada; o dia ruim fica registrado e
  uma hora se desiste dele; sem tempo, para de forma limpa e a chamada seguinte não pede nada duas
  vezes; nenhum item fica para trás com `--verdicts-only`; a página diz que dias faltam.
- **Ponta a ponta** ([`tests/test_end_to_end.py`](tests/test_end_to_end.py)): três
  workers contra o site-alvo.
  - Sem falhas e com falhas passageiras: `ok`, e cada item é comparado campo a campo com
    os dados que o site gerou. O teste também confere que as falhas de fato aconteceram.
  - Layout trocado: `incomplete`.
  - Bloqueio permanente: `error`.
  - Site vazio: `confirmed_empty`.
  - Worker que morre com a primeira página reservada: `ok`, porque a página é recuperada.
  - Aviso listado que dá 404: `incomplete`.
  - Site que responde 429 sem `Retry-After` e põe de castigo quem passa do limite, com
    todos os workers no mesmo IP: `ok` com `max_attempts` 2, e menos respostas
    429 do que boas.
  - Leitura mais longa que o prazo de reserva: `ok`, e a página é lida uma vez só.
  - Erro no próprio código e tarefa que derruba todo worker: tarefas mortas, com o motivo.
  - Layout trocado e depois corrigido: o `requeue-dead` leva de `incomplete` a `ok`.
  - Um worker que recebe ordem de parar termina o que consegue, não pega nada novo e devolve o
    resto.
  - A limpeza apaga todas as chaves de uma execução antiga e poupa as recentes e as não
    terminadas.

## Próximas etapas

1. **Navegador só quando precisa:** pool de Playwright para as páginas que o HTTP não
   lê (desafio em JavaScript no site-alvo), com o motivo de cada escalonamento nas
   métricas.
2. **OpenTelemetry:** um trace por tarefa, da reserva à conclusão.
3. **Outras associações do SIGPub:** a mesma fonte serve outros estados
   (`--association`), mas os rótulos de edição e as mensagens só foram conferidos na AMUPE.

## Limitações conhecidas

- Se o Redis cair, os workers saem com o erro e o compose ou o Kubernetes os reinicia até ele
  voltar. A execução só continua de onde estava se o Redis guardou os dados: no Kubernetes ele
  grava num volume; no compose, só o que o contêiner salvou.
- Uma execução terminada e não gravada em 7 dias é apagada do Redis pela próxima semeadura. O
  `daily` grava cada dia sozinho; as semeadas à mão precisam do `store`.
- O workflow diário começa com o Redis vazio, então um dia interrompido pelo limite de tempo
  recomeça do zero. Com um Redis que dura, o `daily` continua de onde parou.
- Os manifestos do Kubernetes não têm banco de dados, nem Prometheus, nem Grafana: os pods expõem `/metrics` e têm
  as anotações de costume, mas nada ali as lê.
- Ler o PDF da edição de 467 páginas leva cerca de 42 s. A reserva é renovada nesse tempo
  (conferido em 21/12/2026 com prazo de 6 s: lido uma vez, 562 códigos), mas a edição só é
  conferida depois disso.
- SIGPub: só se chega a uma edição por uma matéria dela. Uma edição do dia em que
  nenhuma matéria aparece na busca nunca é baixada nem conferida.
- SIGPub: os rótulos de edição aceitos são os vistos em 20/12/2026 (`4246` e
  `4246a extraordinária`). Outro formato mata a listagem com `UnknownStructure`, de
  propósito.

## Licença

MIT.
