[← README](../../README.pt-BR.md)

# Limitações conhecidas

- Se o Redis cair, os workers saem com o erro e o compose ou o Kubernetes os reinicia até ele
  voltar. A execução só continua de onde estava se o Redis guardou os dados: no Kubernetes ele
  grava num volume; no compose, só o que o contêiner salvou.
- Uma tarefa de várias requisições (uma sessão de navegador, ou uma página e o token do formulário dela) ainda
  segura a vaga enquanto espera a vez de cada uma depois da primeira.
- Workers da versão 1.0.0 e de uma posterior não podem rodar no mesmo Redis ao mesmo tempo: os antigos pegam
  tarefa sem olhar o site. As tarefas que eles deixaram são aproveitadas.
- Uma execução terminada e não gravada em 7 dias é apagada do Redis pela próxima semeadura. O
  `daily` grava cada dia sozinho; as semeadas à mão precisam do `store`.
- O workflow diário começa com o Redis vazio. O dia em que o tempo acaba continua na execução seguinte,
  mas o de uma máquina perdida, ou parada pelo GitHub, recomeça do último ponto salvo.
- O `reread` e o `cases save` precisam do Redis da execução. O workflow diário começa com um vazio, e as páginas de um dia que falhou lá
  se perdem com ele: elas citam pessoas, algumas com CPF, então não são publicadas. O dia é coletado de novo.
- O bucket foi testado no moto e no SeaweedFS, nunca na AWS: as permissões, o custo e a exclusão depois de 30 dias não foram
  vistos funcionando. O SeaweedFS cria um bucket que não existe, sem a regra; a AWS recusa a página, que fica no Redis. Os
  manifestos do Kubernetes e o workflow diário não usam bucket.
- O GitHub atrasa as execuções agendadas: a primeira, marcada para as 04:37 de 22/12/2026, foi criada às
  12:16. O vigia que avisa quando nenhuma agendada começou também é agendado pelo GitHub.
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
- Carolina do Norte: os códigos extras de categoria carregam por script na página de cada licitação e
  não são coletados, nem os arquivos dos anexos (o nome, o tamanho e o link são). `daily` e
  `seed-missing` só aceitam fontes coletadas por dia; o workflow diário a semeia por conta própria.
- Carolina do Norte: workers que começam juntos podem pedir cada um um token antes de o primeiro ser
  guardado, então pode haver até um por vaga (`FLEET_CONCURRENCY`).
- Crossref: a faceta é uma contagem da mesma API, não uma segunda fonte, e a documentação antiga dela
  diz que as contagens são processadas em lote a cada 24 horas. Nos três dias medidos ela bateu com a
  caminhada exatamente; um dia em que não bater fica `incomplete`, nunca `ok`.
- Crossref: o cursor é percorrido página a página, e nas páginas lidas a Crossref não diz quanto
  tempo ele vale. Um dia retido tempo demais por novas tentativas pode precisar rodar de novo.
- O percurso da listagem recomeça se uma licitação abre ou fecha no meio. Depois de
  `FLEET_MAX_ATTEMPTS` (5 por padrão) vira tarefa morta, para rodar de novo com `requeue-dead`.
- Proxies: tempo esgotado não conta para o proxy nem para o site, então um proxy que trava sem responder
  não é posto de lado; a tarefa tenta de novo. O Chromium não aceita proxy SOCKS5 com senha.
- Alertas: não há Alertmanager, então ninguém é avisado; eles aparecem no Prometheus. Os manifestos do
  Kubernetes não têm Prometheus nenhum.
