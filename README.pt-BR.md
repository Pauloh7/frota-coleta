# scraping-fleet

[![CI](https://github.com/Pauloh7/scraping-fleet/actions/workflows/ci.yml/badge.svg?branch=main)](https://github.com/Pauloh7/scraping-fleet/actions/workflows/ci.yml)
[![Coleta diária](https://github.com/Pauloh7/scraping-fleet/actions/workflows/daily.yml/badge.svg)](https://github.com/Pauloh7/scraping-fleet/actions/workflows/daily.yml)

[English](README.md) · **Português**

**[Veja os resultados de cada dia](https://pauloh7.github.io/scraping-fleet/pt.html)**, inclusive os ruins.

**Coleta distribuída que prova que pegou tudo.** Os workers dividem uma fila e um só ritmo por site.
Cada execução termina com um veredito, que só diz `ok` quando contagens independentes batem.

Escalar um coletor piora a falha silenciosa: com 20 workers, uma página truncada ou um layout novo
some no meio de milhares de requisições bem-sucedidas. Aqui, cada página só vira dado se foi lida por
inteiro, e o que não foi fica registrado com o motivo.

![A semeadura publica no Redis, que guarda a fila, as novas tentativas, o ritmo e o estado da execução. Os workers reservam tarefas e fazem os pedidos ao site. O KEDA escala os workers pelo trabalho que falta. O veredito compara as contagens, e a execução vai para o banco.](docs/img/how-it-works.pt-BR.svg)

## Em sites reais

O [Diário Oficial dos Municípios de Pernambuco](https://www.diariomunicipal.com.br/amupe/): 193
entidades, cerca de 800 pedidos por dia útil e um servidor que
[bloqueia quem pede demais](docs/pt-BR/sigpub.md#o-site-limita-por-volume-e-responde-429-sem-prazo).
Cada dia é conferido contra os códigos impressos nos PDFs das edições daquele dia.

| Diário de | Anunciado pelo site | Lido | Códigos nos PDFs | Veredito |
|---|---:|---:|---:|---|
| 17/12/2026 | 567 | 567 | 567 | [`ok`](examples/verdict_amupe_2026-12-17.json) |
| 18/12/2026 | 606 | 606 | 606 | [`ok`](examples/verdict_amupe_2026-12-18.json) |

Agora ele roda [todo dia no GitHub Actions](docs/pt-BR/sigpub.md#coletado-todo-dia). O resultado de
cada dia, inclusive dos ruins, vai para o
[branch `data`](https://github.com/Pauloh7/scraping-fleet/tree/data) e para a
[página de resultados](https://pauloh7.github.io/scraping-fleet/pt.html).

O [portal de fornecedores da Carolina do Norte](docs/pt-BR/ncevp.md), nos Estados Unidos, só mostra a
listagem a um navegador. A frota abre um para isso e para mais nada: a listagem por clique, depois cada
licitação e os anexos dela por HTTP puro.

| Abertas em | Anunciado pelo site | Lido | Linhas na planilha dele | Veredito |
|---|---:|---:|---:|---|
| 21/12/2026 | 209 | 209 | 209 | [`ok`](examples/verdict_ncevp_2026-12-21.json) |
| 21/12/2026, mais tarde, com 380 anexos | 210 | 210 | 210 | [`ok`](examples/verdict_ncevp_attachments_2026-12-21.json) |

A [API REST da Crossref](docs/pt-BR/crossref.md) é JSON, percorrida por cursor, uma cadeia por dia.
Lá cada tipo de obra é um grupo, e a contagem que a API dá por tipo tem de ser igual ao que a
caminhada trouxe.

| Obras da SciELO Brasil indexadas em | Anunciado pela API | Lido | Grupos (dia, tipo) | Veredito |
|---|---:|---:|---:|---|
| 17 a 19/12/2026 | 5.060 | 5.060 | 7 | [`ok`](examples/verdict_crossref_2026-12-21.json) |

## O que tem nele

- **Uma fila que sobrevive aos workers** (Redis Streams): a tarefa só sai quando termina. Se um
  worker morre, outro assume a tarefa dele.
- **Um ritmo que a frota inteira respeita**: diminui quando o site responde 429, guarda o limite que
  encontrou e fica abaixo dele enquanto a execução dura.
- **Nenhuma vaga espera um site**: o worker só pega tarefa de um site que pode receber pedido agora, então um
  site em pausa não para os outros.
- **Nova tentativa só para o que é passageiro**: um erro de rede volta mais tarde; um layout
  desconhecido para na hora, para alguém olhar.
- **Navegador só quando precisa** (Playwright): cada fonte diz que páginas pedem um. Essas vão para uma
  faixa própria, atendida por uma imagem com Chromium (1,15 GB), e o resto roda numa sem ele (323 MB).
  Ele espera a mesma vez que todo o resto e diz que é um navegador sem janela.
- **Proxies**, se você tiver: o que falha fica de lado por um tempo, um site fora do ar não conta contra
  ele, e nada sai sem um deles. Eles não fazem a frota pedir mais.
- **Um veredito**: anunciado = listado = lido = conferência independente. Qualquer outra coisa é
  `incomplete`, `suspect` ou `error`, com o motivo.
- **Escala automática no Kubernetes** (KEDA): de zero a 8 workers pelo trabalho que falta, e de zero
  a 2 com navegador pelas listagens que faltam.
- **As páginas que não soube ler, guardadas**: no Redis ou num bucket S3. O leitor corrigido as lê sem pedir nada ao site, e
  elas podem virar [casos de teste](docs/pt-BR/running.md).
- **Histórico em MySQL**: todas as versões de cada item, e só os dias que faltam são coletados.
- **Métricas e alertas** no Prometheus e no Grafana, cada regra de alerta com teste; **um trace por
  tarefa** (OpenTelemetry, no Jaeger); 417 testes, parte deles com Redis, MySQL, S3 (SeaweedFS) e Chromium de verdade,
  e mypy, no [CI](.github/workflows/ci.yml).

![Grafana durante uma execução: cerca de 40 pedidos por segundo, a fila subindo a 4.000 tarefas e caindo a zero, e as páginas que vieram bloqueadas ou incompletas.](docs/img/grafana.png)

É uma execução de 6.000 avisos no site de teste, com 5% de erros, 20% das listagens truncadas e 3%
das páginas bloqueadas de propósito. Uma listagem veio truncada nas 5 tentativas, e o veredito acusou:
`incomplete`, 5.980 de 6.000. Mandar só essa tarefa de volta levou a `ok`, com 6.000 de 6.000
([os dois vereditos](examples/requeue_dead_2026-12-21.json)).

Com mais workers ela coleta mais sites ao mesmo tempo, e nunca pressiona mais um site. Com 32 sites, 8
workers de 8 vagas são 7,9 vezes mais rápidos que 1; com um site só, fazem as mesmas 19 requisições por segundo
([como foi medido, e o que limitava antes](docs/pt-BR/measurements.md#mais-workers-22122026)).

![Requisições por segundo com 1, 2, 4 e 8 workers: com 32 sites vai de 109 a 541 com 32 vagas por worker e de 37 a 290 com 8; com um site fica em 19.](docs/img/scale.pt-BR.svg)

## Experimentar

Sem Docker, com o site de teste e um Redis em memória, num processo só:

```
python -m venv .venv && .venv/Scripts/pip install -e ".[dev]"
.venv/Scripts/python -m fleet demo --workers 4 --faults '{"p_5xx": 0.1, "p_truncate": 0.3}'
```

No Linux e no macOS, use `.venv/bin/` no lugar de `.venv/Scripts/`.

A frota inteira, com 3 workers, Prometheus e Grafana (<http://localhost:3001/d/fleet>):

```
docker compose up -d --build
docker compose run --rm --no-deps worker python -m fleet seed notices http://target:8001/notices
docker compose run --rm --no-deps worker python -m fleet verify <execução>
```

O banco, as falhas e o Kubernetes estão em [Rodar](docs/pt-BR/running.md).

## Ler mais

| | |
|---|---|
| [Como funciona](docs/pt-BR/how-it-works.md) | fila, novas tentativas, desligamento, ritmo, leitura, cada veredito e o site de teste, em que as falhas são ligadas de propósito |
| [O Diário Oficial](docs/pt-BR/sigpub.md) | o que é conferido, como o site limita os pedidos e a coleta diária |
| [Uma listagem que precisa de navegador](docs/pt-BR/ncevp.md) | o portal da Carolina do Norte, o que o navegador pode fazer, os anexos e os proxies |
| [Uma API JSON, percorrida por cursor](docs/pt-BR/crossref.md) | Crossref: uma cadeia por dia, a faceta como contagem, as regras da API |
| [Rodar](docs/pt-BR/running.md) | as duas imagens, compose, alertas e traces, banco de dados, Kubernetes com KEDA |
| [Decisões técnicas](docs/pt-BR/decisions.md) | por que Redis Streams, por que sem Scrapy, por que um ritmo por site, quanto cada escolha custa e o que mudaria com 100 vezes o volume |
| [Medições](docs/pt-BR/measurements.md) | os números de cada execução e como foram tirados |
| [Testes](docs/pt-BR/tests.md) | o que cada arquivo prova |
| [Limitações conhecidas](docs/pt-BR/limitations.md) | o que ele não faz |

O código, os nomes e as mensagens estão em inglês. Os textos que o leitor procura no diário
("Mostrando 1 a 25 de…", "Nenhuma matéria encontrada…") ficam em português, porque são os do site.

## Próximas etapas

1. **Outras associações do SIGPub:** a mesma fonte aceita outros estados (`--association`), mas os
   rótulos de edição e as mensagens só foram conferidos na AMUPE.
2. **Um Alertmanager**, para os alertas chegarem a alguém em vez de esperar no Prometheus.

Dois projetos irmãos olham a detecção de bots, um de cada lado:

- O [fingerprint-lab](https://github.com/Pauloh7/fingerprint-lab) mede o que os clientes de raspagem
  revelam (impressões de TLS, HTTP/2 e JavaScript), entre eles o curl_cffi e o Playwright, os dois que
  esta frota usa.
- O [sensor-readout](https://github.com/Pauloh7/sensor-readout) mede o que o detector lê: roda um script
  de detecção de bots num Chromium instrumentado e mostra as APIs do navegador que ele toca, e o que
  mudou desde a versão anterior, mesmo com o script ofuscado.

## Licença

MIT.
