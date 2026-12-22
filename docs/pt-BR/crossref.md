[← README](../../README.pt-BR.md)

# Uma API JSON, percorrida por cursor

[`fleet/sources/crossref.py`](../../fleet/sources/crossref.py) coleta as obras que um prefixo de
DOI teve indexadas na [Crossref](https://www.crossref.org/) em cada dia. O prefixo padrão é
`10.1590`, das revistas da SciELO Brasil.

```
python -m fleet seed crossref --from 2026-12-17 --until 2026-12-19 [--prefix 10.1590]
```

O workflow [Daily collection](../../.github/workflows/daily.yml) pega o dia anterior, e até mais dois
enquanto faltar algum, e só guarda os vereditos:

```
python -m fleet daily crossref --since 2026-12-21 --limit 3 --max-minutes 20 --verdicts-only
```

Aqui não há páginas para interpretar, mas a pergunta é a mesma: a caminhada trouxe todas as obras?

## Como percorre

- **Uma cadeia de tarefas por dia.** O primeiro pedido manda `cursor=*`, e cada resposta dá o
  `next-cursor`. Um cursor não se divide, então cada dia é percorrido uma página por vez. Os dias é
  que rodam lado a lado.
- **1.000 obras por página**, o máximo que a API dá. Uma página curta ou vazia encerra o dia, se
  até ali a caminhada leu tantas obras quanto o `total-results`: em 21/12/2026, a página depois de uma curta veio vazia e sem `next-cursor`.
- **Pedido como o programa que é.** Para sites, o fetcher se parece com o Chrome. A API é pedida com
  curl puro, `User-Agent: fleet/1.0 (Crossref client)` e sem as client hints de navegador
  (`test_the_api_is_asked_as_a_program_not_as_a_browser`).

## O que é conferido

A primeira página pede também a faceta `type-name:*`: quantas obras do dia são de cada tipo.
- Cada (dia, tipo) é um grupo, e a contagem da faceta é o total anunciado dele. As obras daquele tipo
  que a caminhada trouxe têm de ser exatamente essas.
- A faceta tem de somar o `total-results`.
- A página curta que deixa obras faltando é pedida de novo, até 5 vezes. Em 22/12/2026 a API respondeu 200 com
  total de 725 e só 714, 701 e 689 obras, em 3 de 13 pedidos do mesmo dia
  ([cada resposta](../../examples/crossref_short_pages_2026-12-22.json)). Se nunca vier inteira, a tarefa morre e
  o dia não sai `ok`.
- Toda página seguinte tem de trazer o mesmo `total-results` da primeira, e só tipos que a primeira
  contou. Senão o índice mudou durante a caminhada, o que as [dicas da
  Crossref](https://www.crossref.org/documentation/retrieve-metadata/rest-api/tips-for-using-the-crossref-rest-api/)
  dizem que pode acontecer, e o dia tem de ser coletado de novo em vez de ser aceito.
- DOI repetido dentro de uma página, obra sem DOI e tipo que o `GET /types` não tem são erro, não são
  pulados.

A faceta é uma contagem da mesma API, não uma segunda fonte. Ela pega uma caminhada que pulou ou
repetiu obras, não uma obra que falte no próprio índice.

## Medido em 21/12/2026

Execução `20261221T220931Z-5571`, três dias da SciELO Brasil, um worker com 3 vagas no Windows 11
([veredito e conferência por fora](../../examples/verdict_crossref_2026-12-21.json)):

| Indexadas em | Faceta: total | Faceta: por tipo | Coletadas | Veredito |
|---|---:|---|---:|---|
| 17/12/2026 | 1.239 | 1.236 artigos, 3 conteúdos postados | 1.239 | |
| 18/12/2026 | 2.212 | 2.175 artigos, 27 conteúdos postados, 10 componentes | 2.212 | |
| 19/12/2026 | 1.609 | 1.604 artigos, 5 conteúdos postados | 1.609 | |
| | **5.060** | 7 grupos | **5.060 DOIs distintos** | `ok` |

- 91 s para a semeadura e o worker terminarem. Os primeiros pedidos levaram um 429, a frota pausou
  30 s e seguiu a um pedido a cada 10 s.
- Conferido por fora da frota: logo depois da execução, a contagem da própria API para cada dia e tipo
  (`rows=0`) era igual à coletada, tipo por tipo.

## As regras da API, lidas em 21/12/2026

Em [access and authentication](https://www.crossref.org/documentation/retrieve-metadata/rest-api/access-and-authentication/):
- sem chave e sem cadastro;
- o pool público aceita 1 pedido por segundo e 1 por vez em listas, e responde 429 acima disso;
- com `mailto` (defina `FLEET_CONTACT`), os pedidos vão para o pool educado, 3 por segundo. O
  endereço vai na query e no User-Agent. É opcional, e a frota não manda nenhum por padrão.

Cada pedido levou de 3,2 a 4,1 s naquele dia, a página vazia também (um dia percorrido à mão: 1.000,
239 e 0 obras), então a fonte mantém 5 s entre pedidos
(`min_interval_ms`), e o ritmo da frota diminui a partir daí se a API pedir.

Os metadados são livres para reúso: a Crossref diz que quase nenhum está sujeito a direito autoral.
Os resumos podem estar, então não são pedidos (`select=DOI,type,title,container-title,issued`).

## Testado

[`tests/test_crossref.py`](../../tests/test_crossref.py) contra [um dublê da
API](../../tests/fake_crossref.py) que serve as 1.239 obras gravadas de 17/12/2026, em páginas de 100:
- o dia gravado inteiro, 13 pedidos e a faceta pedida uma vez;
- três dias lado a lado, e um dia vazio, que é `confirmed_empty`;
- uma obra que a caminhada pulou (a primeira, uma do meio, a última), uma obra dada duas vezes, um
  total que muda no meio, uma faceta que não fecha: nenhum termina `ok`;
- a página em que faltam 1, 20 ou 39 obras (a primeira, uma do meio, a última) é pedida de novo e o dia termina
  `ok`; se em toda resposta falta uma, nunca termina. Isso só foi visto no dublê: as 16 execuções reais feitas
  depois da correção receberam todas as páginas inteiras;
- um 429 e uma resposta cortada são tentados de novo;
- página cheia sem `next-cursor` e um 200 que não é a API são erro.
