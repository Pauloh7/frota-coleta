[← README](../../README.pt-BR.md)

# Testes

`pytest -n 5`: 417 testes, que levam de um a dois minutos (25/12/2026). Usam um Redis em memória, e os de
navegador precisam de `playwright install --only-shell chromium`.
Com `TEST_REDIS_URL`, os de fila e os de ponta a ponta rodam contra um servidor de verdade,
cujo banco é **apagado** antes de cada teste. O [CI](../../.github/workflows/ci.yml) faz os dois, e
também sobe a frota no compose com falhas ligadas e num cluster kind com KEDA, e exige
veredito `ok` nos dois. Ele para se os testes cobrirem menos de 88% do pacote (92% em
25/12/2026, linhas e desvios; os comandos do `cli.py` são os menos cobertos, com 68%). O CI também confere os tipos do pacote com mypy e testa as regras de alerta
com `promtool test rules` ([`infra/alerts_test.yml`](../../infra/alerts_test.yml)): cada regra dispara
quando deve e fica quieta logo antes.

- **Leitura do site-alvo** ([`tests/test_notices.py`](../../tests/test_notices.py)): o HTML que
  o próprio site gera e mutações dele. Primeira, uma do meio e última linha removidas;
  `td` trocado por `th`; com e sem `<tbody>`; classe da tabela trocada; resumo ausente;
  link quebrado; totais que se contradizem; frase de "nenhum aviso" e formulário de
  bloqueio soltos numa página com resultados; cada campo do detalhe vazio e ausente;
  valor e data fora do formato. Nenhuma mutação sai como página lida com menos avisos.
- **Cliente HTTP** ([`tests/test_fetcher.py`](../../tests/test_fetcher.py)): um worker com 25 tarefas ao
  mesmo tempo tem 25 conexões, e não as 10 que o curl_cffi abre por padrão.
- **Páginas guardadas** ([`tests/test_kept.py`](../../tests/test_kept.py)): um leitor do diário que não conhece o
  rótulo da edição recusa as listagens gravadas; corrigido, o `reread` leva a execução a `ok`, e o site recebe os mesmos
  pedidos que receberia se o rótulo fosse conhecido desde o início. Página ainda recusada segue morta; bloqueio e 404
  não guardam página; o limite por execução vale; tarefa reenfileirada no meio não é tocada; as páginas ficam fora do
  arquivo que pode ser publicado.
- **Páginas recusadas como casos** ([`tests/test_cases.py`](../../tests/test_cases.py)): as páginas do diário recusadas por um
  leitor que não conhece o rótulo são salvas, aceitas quando ele é corrigido e recusadas de novo se a correção é desfeita.
  Campo lido diferente é percebido; recusa e leitura vazia nunca são aceitas; salvar de novo mantém o que foi editado à
  mão. Os casos em `cases/` e `tests/data/cases/` também são conferidos aqui; o repositório ainda não tem nenhum.
- **Páginas recusadas num bucket** ([`tests/test_bucket.py`](../../tests/test_bucket.py)), no moto aqui e no SeaweedFS com
  `TEST_S3_ENDPOINT`: a execução termina `ok` com as páginas lidas do bucket. Com ele fora do ar, inexistente ou recusando a
  chave, a página fica no Redis e é contada. Bucket fora do ar na volta é erro, não página que falta, e nada muda na
  execução; objeto cortado ou danificado também é erro. A preparação não mexe nas regras dos outros.
- **Fila e ritmo** ([`tests/test_queue.py`](../../tests/test_queue.py)): não publicar a mesma
  URL duas vezes; tarefa reagendada só volta depois da espera; tarefa de worker morto
  volta para outro; reserva renovada não, e renovar nunca toma a tarefa de volta; workers
  que devolvem tarefas agendadas ao mesmo tempo não as duplicam; tarefa reenfileirada volta
  inteira, com a contagem zerada; concluir a mesma tarefa duas vezes não estraga a contagem; o ritmo
  vale entre workers; 429 pausa o domínio; 429 seguidos alongam a pausa sem mexer no
  ritmo; a rajada de 429 conta uma vez; o piso aprendido, mantido enquanto há pedidos; sem 429, o intervalo volta ao
  mínimo.
- **Escolha do site** ([`tests/test_sites.py`](../../tests/test_sites.py)): o site que não está na vez é pulado, e
  vem assim que a vez chega; um site em pausa não para os outros; um site pequeno não espera um grande; 6 workers
  em 60 tarefas nunca pegam a mesma; depois de cada uma de 150 operações sorteadas, toda tarefa está ou reservada
  ou na lista do site dela; tarefas enfileiradas pela versão 1.0.0 não são esquecidas; vagas ociosas procuram
  trabalho uma por vez.
- **SIGPub** ([`tests/test_sigpub.py`](../../tests/test_sigpub.py)): páginas reais do diário da
  AMUPE, baixadas em 20/12/2026 (busca, listagem de um dia, listagem de duas páginas,
  busca vazia, matérias, o PDF extraordinário inteiro, 4 páginas do normal e 5
  de 21/12/2026 com bytes nulos e códigos citados), e mutações
  delas: primeiro, meio e último cartão removidos; cartão com outra classe; código
  vazio; outro dia; outra entidade; resumo ausente; mensagem de vazio com outro texto e
  solta numa página com resultados; corpo e rodapé da matéria ausentes; edição, dia e
  código que não conferem; rótulos de edição desconhecidos.
- **SIGPub, a cadeia inteira** ([`tests/test_sigpub_end_to_end.py`](../../tests/test_sigpub_end_to_end.py)):
  a frota coleta um dia sem rede, a partir das páginas de busca gravadas: 193 entidades, 30
  matérias e a edição. As páginas das matérias e o PDF são derivados do que foi gravado,
  como o arquivo explica. Termina `ok` com um pedido por página. Um código só no PDF, ou
  ausente dele, é `suspect`. Um cartão a menos na página 2, um 404 na página 2, uma entidade
  fora do ar e a mensagem de vazio com outro texto nunca terminam `ok`.
- **Carolina do Norte** ([`tests/test_ncevp.py`](../../tests/test_ncevp.py)): páginas e planilha
  gravadas em 21/12/2026, e mutações delas: primeira, uma do meio e última linha removidas de cada
  página; cada célula da primeira, de uma do meio e da última linha vazia; colunas renomeadas; página
  pulada, repetida ou não percorrida; contagem ausente, ainda atualizando ou mudando no caminho; linha
  a menos na planilha ou só nela; cada campo do detalhe ausente, mesmo os opcionais; o 200 de um
  identificador que não existe. Anexos, a partir da resposta gravada: o primeiro, um do meio e o último
  de 17 faltando em duas páginas; menos páginas lidas que o `PageCount`; a
  resposta gravada de 18 anexos em duas páginas, com `MoreRecords` falso nas duas; um repetido; cada campo
  vazio ou de outro tipo; um ligado a outra licitação; contagem sem lista. Nenhum sai como anexos a
  menos.
- **Navegador** ([`tests/test_browser.py`](../../tests/test_browser.py)): Chromium de verdade contra um
  [dublê daquele portal](../../tests/fake_evp.py). Um 429 em qualquer etapa pausa a frota sem esperar a
  etapa estourar o prazo; num 403 não se insiste; linhas que mudam de página fazem o percurso
  recomeçar; uma linha perdida nunca termina `ok`; toda etapa espera a sua vez; os detalhes nunca abrem
  o navegador. Cada detalhe traz os anexos com o token da sessão, o 20º em duas páginas; um anexo que
  falta na lista, ou ligado a outra licitação, nunca termina `ok`; um token que para de valer é
  trocado. Workers leves e de navegador pegam só a própria faixa.
- **Proxies** ([`tests/test_proxies.py`](../../tests/test_proxies.py)), pequenos, na própria máquina: todo
  pedido passa por eles, os do navegador também; um morto é posto de lado; com todos fora, o site não
  recebe nada; mais proxies não aumentam o ritmo; as credenciais não estão em log, veredito nem chave
  do Redis. Um site fora do ar atrás de um proxy vivo, um proxy que responde 502 ao CONNECT e um que não
  responde o deixam em uso, por HTTP, HTTPS e no Chromium; os erros que o curl_cffi e o Chromium deram
  em 21/12/2026 são cada um atribuídos ao lado certo.
- **Banco de dados** ([`tests/test_storage.py`](../../tests/test_storage.py)), em SQLite aqui e em
  MySQL com `TEST_DATABASE_URL`, cujas tabelas da frota são **apagadas**: as migrações criam
  exatamente os modelos; a execução coletada volta idêntica, e gravá-la de novo não acrescenta
  nada; item alterado ganha versão nova e a execução antiga mantém a dela; contagem errada e
  falha no meio não deixam nada para trás; quatro gravações ao mesmo tempo dão certo; execução
  incompleta não tem itens até ser corrigida; só os dias que faltam são semeados. As mudanças entre
  execuções só saem de duas execuções `ok`: uma `incomplete` no meio é pulada.
- **Coleta diária** ([`tests/test_daily.py`](../../tests/test_daily.py)), sem rede: só os dias que
  faltam, um depois do outro; a falha passageira ganha outra rodada; o dia ruim fica registrado e
  uma hora se desiste dele, até o leitor mudar; todo código que não bate é guardado; sem tempo, para de forma limpa e a chamada seguinte não pede nada duas
  vezes; nenhum item fica para trás com `--verdicts-only`; a página diz que dias faltam.
- **Página de resultados** ([`tests/test_page.py`](../../tests/test_page.py)): os dias ruins e os que faltam
  aparecem; o que difere é marcado no gráfico; o que o site escreveu é escapado, e só link do portal vira
  link; sem script e sem nada carregado de fora; os dois idiomas têm os mesmos textos.
- **Dia deixado no meio** ([`tests/test_halfway.py`](../../tests/test_halfway.py)): parado depois de 2, 100,
  200 e 215 pedidos, ele continua num Redis vazio, termina com o veredito de um dia sem interrupção e não
  pede nenhuma página duas vezes; o arquivo não tem título nem texto de matéria; um arquivo danificado é
  ignorado e o dia recomeça; uma tarefa aberta que sumiu da fila impede a gravação.
- **Crossref** ([`tests/test_crossref.py`](../../tests/test_crossref.py)): [na página dela](crossref.md#testado).
- **Traces** ([`tests/test_tracing.py`](../../tests/test_tracing.py)), guardados em memória: toda
  tarefa de uma execução com falhas 5xx tem seu trace, com a espera, o pedido, a leitura e a gravação,
  ou a falha que a fez voltar; cada detalhe tem vínculo com a listagem que o publicou; a tarefa morta é
  um erro com o motivo; a sessão de navegador mostra cada vez que esperou; sem endpoint nada é montado.
- **Faixas** ([`tests/test_queue.py`](../../tests/test_queue.py)): a tarefa de navegador vai para a
  faixa dela e fica lá ao ser retentada, devolvida, morta ou recolocada; a tarefa de um worker de
  navegador que morreu é pega por outro; um worker com as duas faixas alterna; faixa desconhecida é
  recusada.
- **Ponta a ponta** ([`tests/test_end_to_end.py`](../../tests/test_end_to_end.py)): três
  workers contra o site-alvo.
  - Sem falhas e com falhas passageiras: `ok`, e cada item é comparado campo a campo com
    os dados que o site gerou. O teste também confere que as falhas de fato aconteceram.
  - Layout trocado: `incomplete`.
  - A métrica de tarefas pendentes acompanha a fila com todos os workers ocupados.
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
