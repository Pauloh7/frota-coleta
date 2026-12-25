[← README](../../README.pt-BR.md)

# Rodar

**Num processo só, sem Docker** (Redis em memória com fakeredis, site-alvo numa thread):

```
python -m venv .venv && .venv/Scripts/pip install -e ".[dev]"
.venv/Scripts/python -m fleet demo --workers 4 --faults '{"p_5xx": 0.1, "p_truncate": 0.3}'
.venv/Scripts/playwright install --only-shell chromium
.venv/Scripts/python -m pytest
```

Só os testes com navegador e a [fonte da Carolina do Norte](ncevp.md) precisam do Chromium. O
Playwright é o extra opcional `[browser]` (`pip install ".[browser]"`); o `[dev]` já o traz.

**Duas imagens**, do mesmo [`Dockerfile`](../../Dockerfile), tamanhos de 21/12/2026:

| Imagem | Construção | Tamanho | Atende |
|---|---|---:|---|
| leve (a padrão) | `docker build .` | 323 MB | `FLEET_LANES=http`: toda tarefa por HTTP puro |
| navegador | `docker build --target browser .` | 1,15 GB | `FLEET_LANES=browser`: as tarefas que precisam do Chromium |

Um worker pode atender as duas faixas (`FLEET_LANES=http,browser`), que é o que o `python -m fleet
worker` faz fora do Docker.

**Frota de verdade** (Redis, site-alvo, 3 workers leves e um com navegador, em processos separados,
um servidor S3, Prometheus, Grafana e Jaeger):

```
docker compose up -d --build
curl -X PUT localhost:8001/_faults -H "content-type: application/json" -d '{"p_5xx": 0.05, "p_truncate": 0.2}'
docker compose run --rm --no-deps worker python -m fleet seed notices http://target:8001/notices
docker compose run --rm --no-deps worker python -m fleet verify <execucao> --out items.jsonl
```

Use `--no-deps` no `run`. Sem ele, o compose recria o site-alvo como dependência, e as
falhas ligadas com `PUT` se perdem. O painel fica em <http://localhost:3001/d/fleet>, e o
Prometheus em <http://localhost:9090>, com os alertas em <http://localhost:9090/alerts>. O trace de
cada tarefa fica no Jaeger, em <http://localhost:16686>. Para mudar o número de workers:
`WORKERS=6 BROWSER_WORKERS=0 docker compose up -d`.

Conferido em 21/12/2026: uma execução de 1.234 avisos no compose terminou `ok` e deixou 1.296 traces no
Jaeger, um por tarefa (62 listagens e 1.234 detalhes), cada um com a espera, o pedido, a leitura e a
gravação. O Prometheus lia os 4 workers, o de navegador inclusive, e tinha as 5 regras de alerta
carregadas.

`fleet verify` sai com código 0 só para `ok` e `confirmed_empty`, então dá para usar como
trava num pipeline.

Quando uma execução termina `incomplete` e a causa é corrigida, só as tarefas mortas rodam de novo, e o
veredito é calculado sobre a execução inteira. São dois comandos:

```
docker compose run --rm --no-deps worker python -m fleet reread <execução>
docker compose run --rm --no-deps worker python -m fleet requeue-dead <execução>
```

- O **`reread`** é para a página que veio e o leitor recusou (um layout novo, um rótulo novo). Ela foi guardada,
  então o leitor corrigido a lê sem pedir nada ao site. O que ele descobre, como as matérias de uma listagem, vai
  para a fila como sempre. A página que continua recusada segue morta, com o motivo novo. O `verify` diz quantas
  são (`dead_with_page`).
- O **`requeue-dead`** pede de novo ao site. É para o resto: um 404, um bloqueio, a rede.

Os dois aceitam `--only UnknownStructure`, ou outra classe de falha. Cada execução guarda até 64 MB de páginas,
compactadas (`FLEET_KEPT_PAGES_MB`; 0 não guarda nenhuma). As listagens gravadas do diário ocupam de 24 a 30 KB cada. A
correção tem de estar na imagem que roda o `reread`.

Com `FLEET_S3_BUCKET`, essas páginas vão para esse bucket e o Redis guarda só o endereço delas, então os 64 MB deixam de
limitar quantas ficam. O Compose já o define, com um [SeaweedFS](https://github.com/seaweedfs/seaweedfs), que fala a API do
S3, e chaves locais. Para a AWS, deixe `AWS_ENDPOINT_URL_S3` de fora, dê as credenciais de qualquer das formas que o boto3
lê e rode:

```
python -m fleet bucket --days 30   # cria o bucket, se não houver, e a regra que apaga cada página depois de 30 dias
```

Rode antes dos workers. Ele não mexe nas outras regras do bucket. As páginas podem citar pessoas: mantenha o bucket privado,
que é como a AWS o cria. Quem roda o `reread` ou o `cases save` também precisa de acesso a ele; a partir do repositório, com o
Compose, são `AWS_ENDPOINT_URL_S3=http://127.0.0.1:8333` e as chaves do `docker-compose.yml`.

O `reread` prova a correção uma vez e descarta a página (num bucket o arquivo fica até o prazo acabar, mas nada leva a ele). Para ela ficar como teste, salve-a **antes** do `reread`. Isto roda
a partir do repositório, com o Redis do Compose:

```
python -m fleet cases save <execução> --only UnknownStructure   # uma pasta para cada página, em cases/
python -m fleet cases check                                     # depois da correção: o que o leitor lê em cada página
python -m fleet cases check --accept                            # você comparou com a página, e está certo
```

Daí em diante, o `cases check` e o `pytest` falham se o leitor recusar aquela página de novo ou ler outra coisa nela. Uma
recusa nunca é aceita, nem uma página da qual nada foi lido. A ferramenta não sabe se o que foi lido está certo: essa é a
comparação que você faz antes do `--accept`.

A pasta `cases/` fica fora do git porque a página pode citar pessoas. Para o CI conferir um caso, anonimize os arquivos dele
(a página, e também o `case.json` e o `expected.json`), aceite de novo e mova a pasta para `tests/data/cases/`. Salvar a
execução outra vez não sobrescreve um caso que já está lá.

Semear uma execução apaga do Redis as já terminadas que foram semeadas ou reenfileiradas há
mais de 7 dias (`FLEET_RUN_TTL_S`). Grave no banco (abaixo) ou exporte com `verify --out` o que
quiser guardar.

Para sair por proxies, defina `FLEET_PROXIES` antes do `docker compose up`
([como são usados](ncevp.md#saindo-por-proxies)). No Kubernetes ele vem de um secret opcional:
`kubectl -n fleet create secret generic proxies --from-literal=urls=...`.

## Execuções terminadas num banco de dados

O Redis guarda as execuções em andamento. O [`fleet/storage.py`](../../fleet/storage.py) guarda as
terminadas em MySQL, com SQLAlchemy e migrações do Alembic:

```
docker compose run --rm --no-deps worker python -m fleet migrate
docker compose run --rm --no-deps worker python -m fleet store
```

- **`store`** pega todas as execuções terminadas que estão no Redis, ou as que você indicar. O
  veredito é sempre gravado; os itens, só se o veredito for bom e a quantidade bater com ele.
  Assim, meio dia de coleta nunca se mistura com o resto, e a execução ruim fica registrada.
  Uma execução corrigida com `reread` ou `requeue-dead` pode ser gravada de novo.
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

## No Kubernetes, escalando com a fila

[`k8s/`](../../k8s/) roda a frota com o [KEDA](https://keda.sh) decidindo quantos workers existem:
nenhum sem trabalho, um para cada 50 tarefas que faltam, no máximo 8. Os workers com navegador
são um deployment à parte ([`k8s/worker-browser.yaml`](../../k8s/worker-browser.yaml)), escalado pela
faixa do navegador: nenhum enquanto ela está vazia, no máximo 2, com 1 GiB de memória e `/tmp` e
`/dev/shm` graváveis. Com Docker, `kubectl` e
[kind](https://kind.sigs.k8s.io):

```
kind create cluster
docker build -t scraping-fleet:local . && kind load docker-image scraping-fleet:local
docker build --target browser -t scraping-fleet-browser:local . && kind load docker-image scraping-fleet-browser:local
kubectl apply --server-side -f https://github.com/kedacore/keda/releases/download/v2.21.2/keda-2.21.2.yaml
kubectl -n keda wait --for=condition=Available deployment --all --timeout=180s
kubectl apply -k k8s
k8s/smoke.sh
```

O [`k8s/smoke.sh`](../../k8s/smoke.sh) semeia uma execução com zero workers e exige mais de um em
algum momento, veredito `ok` e zero de novo no fim. O [`k8s/fleet.sh`](../../k8s/fleet.sh) roda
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
