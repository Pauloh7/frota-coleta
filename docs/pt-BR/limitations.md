[← README](../../README.pt-BR.md)

# Limitações conhecidas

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
