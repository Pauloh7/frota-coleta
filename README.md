# frota-coleta

Coleta distribuída que prova que deu certo: vários workers dividem uma fila em Redis
Streams, respeitam um ritmo por domínio que vale para a frota inteira, tentam de novo o
que é passageiro, desistem do que não é, e cada execução termina com um veredito que só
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

## Como funciona

```
                 ┌─────────────── Redis ───────────────┐
 semear ──▶      │ frota:tarefas (stream, grupo frota) │ ◀── XREADGROUP / XAUTOCLAIM
                 │ frota:agendadas (zset: próxima vez) │
                 │ frota:ritmo:{domínio} (SET NX PX)   │
                 │ frota:exec:{id}:*  (estado)         │
                 └─────────────────────────────────────┘
                        ▲          ▲          ▲
                     worker     worker     worker  ── /metrics ──▶ Prometheus ──▶ Grafana
                        │          │          │
                        └──────────┴──────────┴──▶ site (curl_cffi, impressão TLS de Chrome)
```

- **Fila:** a tarefa só sai do stream (`XACK` + `XDEL`) quando termina, com sucesso ou
  morta. Então `XLEN` é o trabalho que falta de verdade, e é o número que um autoscaler
  pode ler. Tarefa reservada por um worker que morreu volta para outro com `XAUTOCLAIM`
  depois do prazo de reserva.
- **Novas tentativas:** rede, 5xx, página incompleta e bloqueio voltam com espera
  exponencial e sorteio, até `FROTA_MAX_TENTATIVAS`. Layout desconhecido, página que se
  contradiz e 404 de algo que a própria listagem mostrou morrem na hora: tentar de novo
  não resolve, e alguém precisa olhar. Um 429 é do site, não da tarefa: a tarefa é adiada
  sem gastar tentativa, até `FROTA_MAX_ADIAMENTOS`.
- **Ritmo** ([`frota/ritmo.py`](frota/ritmo.py)): antes de cada requisição o worker
  precisa pegar a chave `frota:ritmo:{domínio}` com `SET NX PX`. Só um consegue por
  intervalo, somando todos os workers. O intervalo se ajusta sozinho (AIMD):
  - dobra a cada 429 e cai 2% a cada resposta boa;
  - nunca fica abaixo de um piso, que é 1,5 vez o intervalo em que veio o último 429;
  - a rajada de 429 dos pedidos que já estavam em voo conta uma vez só.

  Com `Retry-After`, a frota toda espera esse prazo. Sem ele, a pausa começa em
  `FROTA_ESPERA_429_S` e dobra a cada 429 seguido. Veja abaixo por que isso existe.
- **Fontes** ([`frota/fontes/`](frota/fontes/)): cada fonte diz como semear uma execução
  e como ler cada tipo de tarefa. A leitura devolve as tarefas novas, os totais que a
  página anunciou por grupo, os ids listados, os itens e, se houver, uma conferência
  independente.
- **Leitura do site-alvo** ([`frota/fontes/avisos.py`](frota/fontes/avisos.py)):
  - A listagem diz "Exibindo 41–60 de 1.234". Se vierem menos linhas, é `PaginaIncompleta`, nunca uma página com 19 avisos.
  - As linhas são lidas com ou sem `<tbody>`.
  - Estrutura ausente é `EstruturaDesconhecida`, nunca "zero avisos".
  - A página de bloqueio e a mensagem de "nenhum aviso" só são reconhecidas pelo elemento e pelo texto inteiro, e só quando a estrutura de resultado não está na página.
  - Campo vazio, data impossível e valor fora do formato são erro.
- **Veredito** ([`frota/estado.py`](frota/estado.py)):

| Situação | Quando |
|---|---|
| `ok` | em cada grupo, total anunciado = ids distintos listados; detalhes lidos = listados; se a fonte tem conferência, os ids dela = os listados; nenhuma tarefa morta |
| `vazio_confirmado` | o site disse, com a mensagem exata, que não há avisos |
| `incompleto` | as contagens não batem ou alguma tarefa morreu (o veredito lista quais e por quê) |
| `suspeito` | o site anunciou totais diferentes para o mesmo grupo, ou a conferência independente tem ids que a listagem não tem (ou o contrário) |
| `erro` | a primeira página nunca foi lida |
| `em_andamento` | ainda há tarefas abertas |

## Fonte real: Diário Oficial dos Municípios de Pernambuco

[`frota/fontes/sigpub.py`](frota/fontes/sigpub.py) coleta todas as matérias de um dia do
diário da AMUPE (<https://www.diariomunicipal.com.br/amupe/>), publicado na plataforma
SIGPub. Em 20/12/2026, o `robots.txt` do site tinha só `Disallow:` vazio, sem nenhuma
restrição.

```
python -m frota semear sigpub --associacao amupe --dia 2026-12-17
```

Tarefas, na ordem em que uma publica a outra:

1. **`entidades`**: a página de busca, cujo filtro lista as entidades (193 em 20/12/2026:
   municípios, câmaras, consórcios, a própria AMUPE).
2. **`listagem`**: a busca de cada entidade no dia, página por página. A busca anuncia o
   total ("Mostrando 1 a 25 de 27 matérias."), e a página tem que trazer exatamente a
   faixa anunciada. Cada cartão tem que ter código de 8 dígitos hexadecimais igual ao do
   link, a data do dia pedido, a entidade pedida e uma edição em formato conhecido.
   Uma entidade sem matéria só vale como zero com a mensagem exata do site, e sem
   nenhuma lista na página.
3. **`materia`**: a página de cada matéria. O rodapé de verificação tem que repetir o
   código, a data e a edição, e o corpo não pode estar vazio.
4. **`edicao`**: o PDF de cada edição que alguma matéria citou, uma vez por edição. Os
   códigos identificadores do PDF são a conferência independente.

O veredito só sai `ok` se três coisas baterem com o PDF:
- a soma dos totais que a busca anunciou por entidade;
- os códigos lidos nas listagens;
- os códigos das matérias baixadas.

Uma matéria que está no PDF e não apareceu em nenhuma busca, por exemplo de uma entidade
que não está no filtro, deixa a execução `suspeito`. O mesmo vale para o contrário.

### O site limita por volume, e responde 429 sem prazo

Na primeira coleta (20/12/2026, 16:31), a frota fazia até 2 pedidos por segundo, com 12
em voo. O Apache do site começou a responder 429, sem `Retry-After`. O código de então
pausava 1 s nesse caso e voltava a pedir. Resultado: 956 respostas 429 para 486 boas, e
um castigo que continuou valendo por cerca de 30 minutos depois de a frota parar,
mesmo com um pedido a cada 5 minutos. Daí as regras do ritmo descritas acima:
- 429 sem prazo pausa a frota por 60 s, e a pausa dobra a cada 429 seguido;
- só o primeiro 429 da sequência mexe no ritmo: os seguintes chegam a qualquer
  velocidade enquanto o castigo dura;
- o piso impede que a frota volte a acelerar até o mesmo limite;
- 429 não gasta tentativa da tarefa.

A segunda coleta fazia 0,65 pedido por segundo, medido no primeiro minuto. Ela levou o
primeiro 429 antes de completar 10 minutos, com no máximo 283 respostas boas até ali, e
o castigo voltou. Daí a hipótese de um limite por volume numa janela mais longa, e não
por segundo. Ela não foi verificada: o site não publica a regra.

## O site-alvo

[`alvo/app.py`](alvo/app.py) é um portal de avisos fictício, gerado a partir de uma
semente. Nele dá para ligar de propósito as falhas que um site real só tem de vez em
quando, para provar de forma repetível que a frota pega cada uma, sem forçar o site de
ninguém:

| Falha | O que o site faz |
|---|---|
| `limite_rps` | acima disso por segundo, por cliente, responde 429 com `Retry-After` |
| `prob_5xx` | responde 503 |
| `prob_truncar` | a listagem sai sem a última linha, e a faixa continua dizendo que estão todas |
| `prob_bloqueio` | responde 200 com uma página de "confirme que você não é um robô" |
| `layout_v2_desde` | a partir dessa página, a listagem troca as classes do HTML |
| `latencia_ms` | atraso fixo |

Liga e desliga em tempo de execução: `PUT /_falhas` com o JSON. `GET /_estado` diz
quantas respostas de cada tipo o site deu, para comparar com o que a frota contou.

## Rodar

**Num processo só, sem Docker** (Redis em memória com fakeredis, site-alvo numa thread):

```
python -m venv .venv && .venv/Scripts/pip install -e ".[dev]"
.venv/Scripts/python -m frota demo --workers 4 --falhas '{"prob_5xx": 0.1, "prob_truncar": 0.3}'
.venv/Scripts/python -m pytest
```

**Frota de verdade** (Redis, site-alvo, 3 workers em processos separados, Prometheus e Grafana):

```
docker compose up -d --build
curl -X PUT localhost:8001/_falhas -H "content-type: application/json" -d '{"prob_5xx": 0.05, "prob_truncar": 0.2}'
docker compose run --rm --no-deps worker python -m frota semear http://alvo:8001/avisos
docker compose run --rm --no-deps worker python -m frota verificar <execucao> --saida itens.jsonl
```

Use `--no-deps` no `run`. Sem ele, o compose recria o site-alvo como dependência, e as
falhas ligadas com `PUT` se perdem. O painel fica em <http://localhost:3001/d/frota>, e o
Prometheus em <http://localhost:9090>. Para mudar o número de workers:
`WORKERS=6 docker compose up -d`.

## Medido em 20/12/2026

Windows 11, Docker Desktop 29.7.2, Python 3.12.

**Diário da AMUPE, dia 17/12/2026** (execução `20261220T202624Z-5623`, de 17:26 a 19:37 em
Brasília; 3 workers em processos separados, 1 pedido por vez cada, Redis no Docker):

| | |
|---|---|
| Veredito | `ok`: 193 entidades, anunciado = listados = detalhados = 567, igual aos 567 códigos dos PDFs das 2 edições do dia (4246, com 562, e a extraordinária 4246a, com 5) |
| Tarefas concluídas | 766: 1 página de busca, 196 listagens, 567 matérias, 2 PDFs; nenhuma morta |
| Entidades com matéria no dia | 126 das 193; as outras 67 responderam com a mensagem exata de nenhuma matéria |
| Ritmo | 6 s entre pedidos na retomada final (62 min), com ao menos 2 respostas 429 perto do fim, que a frota absorveu pausando. Antes, a execução foi parada duas vezes por bloqueio do site e retomada do mesmo ponto, sem recomeçar |

Conferência por fora da frota, com os PDFs baixados à parte antes da coleta: os 567
códigos do `itens.jsonl` são exatamente os do PDF da edição 4246 mais os da
extraordinária; a edição de cada item é a do PDF em que ele está; o título de cada uma
das 567 matérias aparece no PDF da sua edição; nenhum campo vazio.
O veredito inteiro está em [`exemplos/veredito_amupe_2026-12-17.json`](exemplos/veredito_amupe_2026-12-17.json).

A primeira tentativa do mesmo dia (execução `20261220T193143Z-6cc0`, abortada) mostrou
por que o veredito existe. Quatro listagens tinham matérias com edição
`4246a extraordinária`, um formato que o leitor ainda não conhecia. As quatro morreram
com `EstruturaDesconhecida`, em vez de virarem entidades com menos matérias. Com tarefa
morta, o veredito daria `incompleto`.

**Frota no compose** (16:14 em Brasília):
- 3 workers, 8 tarefas simultâneas cada, intervalo de 10 ms por domínio.
- Site com 1.234 avisos e falhas `{"limite_rps": 80, "prob_5xx": 0.05, "prob_truncar": 0.2, "prob_bloqueio": 0.03}`.

| | |
|---|---|
| Veredito | `ok`: anunciados = listados = detalhados = 1.234, nenhuma tarefa morta |
| Duração | cerca de 12 s (medido consultando o Redis a cada 2 s) |
| O que o site serviu (`/_estado`) | 62 listagens completas, 22 listagens truncadas, 43 páginas de bloqueio, 66 respostas 503, 1.234 detalhes |
| O que o Prometheus contou, nas duas execuções da sessão | 2.657 respostas 200 e 66 respostas 5xx; 22 `PaginaIncompleta` e 43 `Bloqueio`, os mesmos números do site |

Nenhuma resposta 429 nesse teste. Cada worker tem um IP próprio na rede do compose e
ficou abaixo do limite de 80 por segundo por IP. O 429 apareceu no `demo`, em que todos
os workers saem do mesmo IP: 4 workers, 400 avisos e
`{"limite_rps": 150, "prob_5xx": 0.1, "prob_truncar": 0.3, "prob_bloqueio": 0.05}`.
O site deu 37 respostas 429, 39 de 503, 17 bloqueios e 13 listagens truncadas, e o
veredito saiu `ok` com 400 de 400. A pausa do domínio depois de um 429 tem teste próprio
em [`tests/test_fila.py`](tests/test_fila.py).

**Layout trocado** (`demo`, 4 workers, 400 avisos, `{"layout_v2_desde": 15}`):
- Veredito `incompleto`: 400 anunciados, 280 listados e detalhados.
- 6 tarefas mortas, as páginas 15 a 20, por `EstruturaDesconhecida: listagem: 0 tabelas .lista, esperado 1`.

## Testes

`pytest`: 87 testes, que levam cerca de 18 s (20/12/2026).

- **Leitura** ([`tests/test_leitura.py`](tests/test_leitura.py)): o HTML que o próprio
  site gera e mutações dele. Primeira, uma do meio e última linha removidas; `td` trocado
  por `th`; com e sem `<tbody>`; classe da tabela trocada; resumo ausente; link quebrado;
  totais que se contradizem; frase de "nenhum aviso" e formulário de bloqueio soltos
  numa página com resultados; cada campo do detalhe vazio e ausente; valor e data fora do
  formato. Nenhuma mutação sai como página lida com menos avisos.
- **Fila e ritmo** ([`tests/test_fila.py`](tests/test_fila.py)): não publicar a mesma
  URL duas vezes; tarefa reagendada só volta depois da espera; tarefa de worker morto
  volta para outro; concluir a mesma tarefa duas vezes não estraga a contagem; o ritmo
  vale entre workers; 429 pausa o domínio; 429 seguidos alongam a pausa sem mexer no
  ritmo; a rajada de 429 conta uma vez; o piso aprendido; sem 429, o intervalo volta ao
  mínimo.
- **SIGPub** ([`tests/test_sigpub.py`](tests/test_sigpub.py)): páginas reais do diário da
  AMUPE, baixadas em 20/12/2026 (busca, listagem de um dia, listagem de duas páginas,
  busca vazia, matérias, o PDF extraordinário inteiro e 4 páginas do normal), e mutações
  delas: primeiro, meio e último cartão removidos; cartão com outra classe; código
  vazio; outro dia; outra entidade; resumo ausente; mensagem de vazio com outro texto e
  solta numa página com resultados; corpo e rodapé da matéria ausentes; edição, dia e
  código que não conferem; rótulos de edição desconhecidos.
- **Ponta a ponta** ([`tests/test_ponta_a_ponta.py`](tests/test_ponta_a_ponta.py)): três
  workers contra o site-alvo.
  - Sem falhas e com falhas passageiras: `ok`, e cada item é comparado campo a campo com
    os dados que o site gerou. O teste também confere que as falhas de fato aconteceram.
  - Layout trocado: `incompleto`.
  - Bloqueio permanente: `erro`.
  - Site vazio: `vazio_confirmado`.
  - Worker que morre com a primeira página reservada: `ok`, porque a página é recuperada.
  - Aviso listado que dá 404: `incompleto`.
  - Site que responde 429 sem `Retry-After` e põe de castigo quem passa do limite, com
    todos os workers no mesmo IP: `ok` com `max_tentativas` 2, e os 429 abaixo da
    metade das respostas boas.

## Próximas etapas

1. **Navegador só quando precisa:** pool de Playwright para as páginas que o HTTP não
   lê (desafio em JavaScript no site-alvo), com o motivo de cada escalonamento nas
   métricas.
2. **Kubernetes:** manifestos para kind/k3d e KEDA escalando os workers pelo tamanho do
   stream.
3. **OpenTelemetry:** um trace por tarefa, da reserva à conclusão.
4. **Outras associações do SIGPub:** a mesma fonte serve outros estados
   (`--associacao`), mas os rótulos de edição e as mensagens só foram conferidos na AMUPE.

## Limitações conhecidas

- A trava `frota:relogio`, que devolve as tarefas agendadas ao stream, é apagada sem
  conferir o dono. Se um worker levar mais de 5 s para mover um lote, dois workers podem
  mover a mesma tarefa, o que gera uma cópia. As cópias não estragam o veredito, porque
  os resultados são gravados por id, mas custam uma requisição a mais.
- Uma exceção do próprio código, que não seja uma falha do site, deixa a tarefa
  reservada, e ela volta pelo `XAUTOCLAIM`. Se o erro se repetir sempre, a tarefa fica
  voltando até alguém corrigir. Ainda não há um limite de entregas.
- As imagens do Prometheus e do Grafana no compose não estão com versão fixada.
- A reserva de uma tarefa não é renovada enquanto ela roda. Ler o PDF de uma edição de
  467 páginas levou 42 s, mais que o prazo padrão de 30 s: nesse caso outro worker pega a
  mesma tarefa e baixa o PDF de novo. Na coleta real, o prazo foi de 3 min
  (`FROTA_PRAZO_RESERVA_MS=180000`).
- SIGPub: só se chega a uma edição por uma matéria dela. Uma edição do dia em que
  nenhuma matéria aparece na busca nunca é baixada nem conferida.
- SIGPub: os rótulos de edição aceitos são os vistos em 20/12/2026 (`4246` e
  `4246a extraordinária`). Outro formato mata a listagem com `EstruturaDesconhecida`, de
  propósito.

## Licença

MIT.
