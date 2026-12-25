[← README](../../README.pt-BR.md)

# Como funciona

```
                 ┌─────────────── Redis ───────────────┐
 seed ──▶        │ fleet:tasks, fleet:tasks:browser    │ ◀── XCLAIM / XAUTOCLAIM
                 │   (streams, grupo fleet: 2 faixas)  │
                 │   …:sites, …:site:{domínio}         │
                 │ fleet:scheduled[:browser] (retentar)│
                 │ fleet:pace:{domínio} (SET NX PX)    │
                 │ fleet:run:{id}:*  (estado)          │
                 └─────────────────────────────────────┘
                        ▲          ▲          ▲
                     worker     worker     worker  ── /metrics ──▶ Prometheus ──▶ Grafana
                        │          │          │
                        └──────────┴──────────┴──▶ site (curl_cffi com a impressão TLS do Chrome,
                                                    ou Chromium quando a fonte pede)
```

- **Fila** ([`fleet/queue.py`](../../fleet/queue.py)): a tarefa só sai do stream (`XACK` +
  `XDEL`) quando termina, com sucesso ou morta. Então `XLEN` é o trabalho que falta de
  verdade, e é o número que um autoscaler pode ler. O worker renova a reserva da
  tarefa que está rodando, então uma tarefa lenta continua com o dono; a de um worker que
  morreu vai para outro com `XAUTOCLAIM` depois do prazo de reserva. O que precisa
  acontecer de uma vez só (devolver ao stream uma tarefa agendada, renovar só a reserva que
  ainda é sua, reenfileirar, limpar) é um script Lua.
- **Primeiro o site**: cada site com tarefas esperando tem a lista delas. O worker pega do site que está livre há
  mais tempo e pula os que não estão na vez, então nenhuma vaga segura uma tarefa só para esperar, e um site em
  pausa não para os outros. Em cada worker, só uma vaga por vez procura trabalho.
- **Faixas**: a tarefa que precisa de navegador vai para `fleet:tasks:browser`, as outras para
  `fleet:tasks`, e as novas tentativas ficam na faixa dela. O worker atende as faixas de `FLEET_LANES`.
  A imagem leve (323 MB, sem Playwright) atende `http`; a de navegador (1,15 GB, com Chromium) atende
  `browser` (as duas construídas em 21/12/2026). Assim cada grupo escala pelo próprio trabalho, e um
  pod de 1 GB de memória só fica de pé enquanto há listagem para percorrer.
- **Novas tentativas** ([`fleet/worker.py`](../../fleet/worker.py)): rede, 5xx, página
  incompleta e bloqueio voltam com espera exponencial e sorteio, até
  `FLEET_MAX_ATTEMPTS`. Layout desconhecido, página que se contradiz e 404 de algo que a
  própria listagem mostrou morrem na hora: tentar de novo não resolve, e alguém precisa
  olhar. Um 429 é do site, não da tarefa: a tarefa é adiada sem gastar tentativa, até
  `FLEET_MAX_DEFERRALS`. Uma exceção do próprio código conta como tentativa e termina como
  tarefa morta, com a exceção no motivo. A tarefa que derruba todo worker que a pega é
  abandonada depois de `FLEET_MAX_DELIVERIES` entregas.
- **Páginas guardadas** ([`fleet/kept.py`](../../fleet/kept.py)): quando a tarefa morre porque o leitor recusou a
  página, ela fica no Redis junto da execução, sem os cookies. O `fleet reread` a entrega ao leitor corrigido, e o
  resultado passa pelo mesmo veredito. Página de bloqueio não é guardada: o conteúdo não está nela.
  Com um bucket ([`fleet/bucket.py`](../../fleet/bucket.py)), a página vai para o S3 e o Redis guarda o endereço. Se o bucket
  falha, ela fica no Redis e um alerta avisa. Se ele falha na hora de ler de volta, o `reread` para com erro: só a resposta
  de que o objeto não existe conta como página que se foi.
  O `fleet cases` ([`fleet/cases.py`](../../fleet/cases.py)) salva essas páginas em arquivos, para testar o leitor
  com elas dali em diante.
- **Desligamento**: ao receber SIGTERM, o worker não pega nada novo, tem
  `FLEET_SHUTDOWN_GRACE_S` para terminar o que está fazendo e devolve o resto à fila na hora,
  sem gastar tentativa. Assim, tirar workers não custa trabalho.
- **Ritmo** ([`fleet/pacing.py`](../../fleet/pacing.py)): antes de cada requisição o worker
  precisa pegar a chave `fleet:pace:{domínio}` com `SET NX PX`. Só um consegue por
  intervalo, somando todos os workers. O intervalo se ajusta sozinho (AIMD):
  - dobra no primeiro 429 de uma sequência e cai 2% a cada resposta boa;
  - nunca fica abaixo de um piso, que é 1,5 vez o intervalo em que veio o último 429;
  - o que foi aprendido só é esquecido depois de uma hora sem pedidos;
  - a rajada de 429 dos pedidos que já estavam em voo conta uma vez só.

  Com `Retry-After`, a frota toda espera esse prazo. Sem ele, a pausa começa em
  `FLEET_PAUSE_429_S` (30 s por padrão) e dobra a cada 429 seguido. O motivo está
  no [limite do site real](sigpub.md#o-site-limita-por-volume-e-responde-429-sem-prazo).
- **Fontes** ([`fleet/sources/`](../../fleet/sources/)): cada fonte diz como semear uma
  execução, como ler cada tipo de tarefa e quais precisam de
  [um navegador](ncevp.md) e quais fazem alguns pedidos que dividem cookies (`session_kinds`).
  A leitura devolve as tarefas novas, os totais
  que a página anunciou por grupo, os ids listados, os itens e, se houver, uma
  conferência independente.
- **Leitura do site-alvo** ([`fleet/sources/notices.py`](../../fleet/sources/notices.py)):
  - A listagem diz "Showing 41–60 of 1,234". Se vierem menos linhas, é `IncompletePage`, nunca uma página com 19 avisos.
  - As linhas são lidas com ou sem `<tbody>`.
  - Estrutura ausente é `UnknownStructure`, nunca "zero avisos".
  - A página de bloqueio e a mensagem de "nenhum aviso" só são reconhecidas pelo elemento e pelo texto inteiro, e só quando a estrutura de resultado não está na página.
  - Campo vazio, data impossível e valor fora do formato são erro.
- **Traces** ([`fleet/tracing.py`](../../fleet/tracing.py)): com `OTEL_EXPORTER_OTLP_ENDPOINT`
  definido, cada tarefa é um trace, com um span para cada espera da vez, o pedido (ou a sessão de
  navegador ou de HTTP), a leitura e a gravação. O resultado e a falha são atributos, e a tarefa morta
  é um erro. Cada detalhe tem um vínculo com a listagem que o publicou, para a execução não virar um
  trace só de milhares de spans. O compose manda para o Jaeger (<http://localhost:16686>). Sem a
  variável, nada é registrado.
- **Alertas** ([`infra/alerts.yml`](../../infra/alerts.yml)): o Prometheus levanta um quando tarefas
  morrem, quando um layout deixa de ser lido, quando mais de uma resposta em dez é 429 por 10 minutos,
  quando há trabalho esperando e nada termina por 15 minutos, e quando um proxy falha mais da metade
  das vezes. Cada regra tem teste ([`infra/alerts_test.yml`](../../infra/alerts_test.yml),
  `promtool test rules`, no CI). Não há Alertmanager: eles aparecem em <http://localhost:9090/alerts>.
- **Veredito** ([`fleet/state.py`](../../fleet/state.py)):

| Situação | Quando |
|---|---|
| `ok` | em cada grupo, total anunciado = ids distintos listados; detalhes lidos = listados; se a fonte tem conferência, os ids dela = os listados; nenhuma tarefa morta |
| `confirmed_empty` | o site disse, com a mensagem exata, que não há nada |
| `incomplete` | as contagens não batem ou alguma tarefa morreu (o veredito lista quais e por quê) |
| `suspect` | o site anunciou totais diferentes para o mesmo grupo, ou a conferência independente tem ids que a listagem não tem (ou o contrário) |
| `error` | a primeira página nunca foi lida |
| `running` | ainda há tarefas abertas |

## O site-alvo

[`target_site/app.py`](../../target_site/app.py) é um quadro de avisos fictício, gerado a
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
