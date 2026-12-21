[← README](../../README.pt-BR.md)

# Uma listagem que precisa de navegador

[`fleet/sources/ncevp.py`](../../fleet/sources/ncevp.py) coleta as licitações abertas do
[portal de fornecedores da Carolina do Norte](https://evp.nc.gov/solicitations/), nos Estados Unidos:
o que o estado e seus órgãos estão comprando hoje.

```
python -m fleet seed ncevp
```

## Por que um navegador, e só ali

Pelo HTTP puro, a listagem chega sem nenhuma licitação e sem o total, com ou sem `&page=2` no endereço
([o que o portal respondeu](../../examples/verdict_ncevp_2026-12-21.json), em `the_portal`, em
21/12/2026). Um script da página é que as pede. Já a página de cada licitação chega inteira.

Então a fonte diz que tipo de tarefa precisa de navegador (`browser_kinds`), e só a listagem abre um:

| Tarefa | Como | O que traz |
|---|---|---|
| `listing` | uma sessão de navegador | todas as páginas da listagem e a planilha do botão "Export Results" |
| `detail` | HTTP puro, uma por licitação | número, órgão, tipo, datas, categoria, descrição |

O navegador muda como se chega à página, e nada em quanto se confia nela. Ele entrega as páginas como
foram desenhadas, e o mesmo tipo de leitor as confere ([`fleet/browser.py`](../../fleet/browser.py)):

- **Todo abrir, clicar e baixar espera a sua vez**, a mesma que o HTTP puro espera.
- **Uma recusa encerra a sessão na hora.** Um 429 a algo que um script pediu por trás pausa a frota
  inteira, em vez de parecer uma página que nunca terminou de carregar
  ([testado](../../tests/test_browser.py) em cada etapa da sessão).
- **A página está pronta quando ela diz que está**: nada carregando, a contagem de volta na tela, a
  página pedida marcada como atual e linhas diferentes das da página anterior. Sem esperas fixas.
- **Ele diz o que é.** O User-Agent do Chromium sem janela fica como vem. Outros dois portais ficaram
  de fora em 21/12/2026: o da Califórnia respondeu 403 a ele, e o `robots.txt` do Texas diz
  `Disallow: /` ([as duas respostas](../../examples/verdict_ncevp_2026-12-21.json)).

## O que é conferido

O veredito só é `ok` se três coisas baterem:
- o total que o portal anuncia, igual em todas as páginas percorridas;
- os identificadores lidos nas páginas, sem repetição;
- as linhas da planilha, que o portal escreve de uma vez, sem páginas. Ela não tem identificadores,
  então cada linha é casada por número, título e órgão, uma para uma.

Depois, a página de cada licitação precisa repetir o número e o órgão da listagem.

A planilha e a listagem vêm do mesmo portal. Isso prova que nada se perdeu no caminho, não que o portal
conhece todas as licitações do estado.

Três coisas vistas no site que dariam errado em silêncio:
- Um identificador que não existe é respondido com **status 200** ([resposta
  gravada](../../tests/data/ncevp/detail_missing.html)). A página não tem nenhum dos campos, então é erro.
- A contagem diz "Updating results" com as linhas já na tela. O primeiro percurso leu as 21 páginas
  assim, e o leitor as recusou. Agora a página só está pronta quando a contagem volta
  ([`READY_JS`](../../fleet/sources/ncevp.py)).
- Na página 21 de 21, a seta de "próxima", desativada, aponta para uma página 22 ([página
  gravada](../../tests/data/ncevp/listing_p21.html)).

Se uma licitação abre ou fecha durante o percurso, linhas mudam de página. O total ou um identificador
repetido denuncia, e o percurso recomeça.

## Medido em 21/12/2026

Execução `20261221T210030Z-cc2d`, um worker no Windows 11, um pedido a cada 3 s
([veredito e evidência](../../examples/verdict_ncevp_2026-12-21.json)):

| | |
|---|---|
| Veredito | `ok`: anunciado = listado = detalhado = 209, igual às 209 linhas da planilha; nenhuma tarefa morta |
| Duração | 11 min 37 s, das 18:00:30 às 18:12:07 (horário de Brasília) |
| Conferido fora da frota | número, título e órgão dos 209 itens iguais aos de uma planilha baixada numa sessão anterior; 209 identificadores distintos, todas abertas |
| A listagem de novo, na imagem Docker | 21 páginas e a planilha em 65 s, 209 de 209, com pico de 323 MB de memória |

Naquele dia o site não tinha `robots.txt` (404), e seus [termos de
uso](https://eprocurement.nc.gov/evp-terms-use/open) não falavam de robôs nem de leitura automatizada.
Um pedido a cada 3 s é escolha deste projeto. O nome do servidor responsável por cada licitação está na
página e não é coletado.

## Saindo por proxies

`FLEET_PROXIES` recebe uma lista de `esquema://usuário:senha@host:porta`, separada por vírgulas
([`fleet/proxies.py`](../../fleet/proxies.py)). Vale para o HTTP puro e para o navegador.

- **Um ao acaso entre os saudáveis** a cada pedido, ou a cada sessão de navegador.
- **O que falha fica de lado** por 30 s, dobrando a cada falha seguida até 15 minutos, e a frota inteira
  fica sabendo, pelo Redis.
- **Com todos fora, a frota espera.** Ela nunca sai direto.
- **Eles não a deixam mais rápida.** O ritmo é por site, seja qual for a saída: dez proxies pedem tantas
  páginas por minuto quanto nenhum. Servem para sites que só respondem a alguns países, ou para uma rede
  que só deixa sair por proxy, não para contornar um limite
  (`test_more_proxies_do_not_ask_for_more_pages_per_minute`).
- **As credenciais ficam no processo.** Nos logs, nas métricas e no Redis, um proxy é `host:porta#abc123`.

Testado com proxies pequenos na mesma máquina ([`tests/test_proxies.py`](../../tests/test_proxies.py)),
não com um provedor comercial.
