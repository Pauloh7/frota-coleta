[← README](../../README.pt-BR.md)

# O Diário Oficial, coletado todo dia

## Fonte real: Diário Oficial dos Municípios de Pernambuco

[`fleet/sources/sigpub.py`](../../fleet/sources/sigpub.py) coleta todas as matérias de um dia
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
   códigos identificadores do PDF são a conferência independente. Só valem os do rodapé de uma matéria:
   uma matéria pode citar o código de outra.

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
mesmo com um pedido a cada 5 minutos. Daí as [regras do ritmo](how-it-works.md#como-funciona):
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
[tabela de medições](measurements.md#medido-em-20122026)) e 18/12/2026, cujo último veio 58 minutos depois do início,
pelas [leituras do ritmo no Redis](../../examples/pace_amupe_2026-12-18.md). Nas mesmas leituras, o piso
aprendido com os 429 some uma hora depois, com a execução ainda em andamento: o `record_ok` só o
renovava quando o valor mudava. Agora toda resposta o renova, e o intervalo mínimo deste site é de
10 s. Um dia útil inteiro a 10 s:
18/12/2026 de novo, no [GitHub Actions](https://github.com/Pauloh7/scraping-fleet/actions/runs/51057760258) em
22/12/2026, `ok` com 606 de 606 em 135 minutos.

## Coletado todo dia

O workflow [Daily collection](../../.github/workflows/daily.yml) coleta no GitHub Actions o diário do dia
anterior, e mais um dia enquanto faltar algum. O
[branch `data`](https://github.com/Pauloh7/scraping-fleet/tree/data) mostra o resultado dia a dia,
inclusive as execuções ruins.

```
python -m fleet daily sigpub --association amupe --since 2026-12-17 --limit 2 --max-minutes 300 --halfway halfway.json
python -m fleet history sigpub --association amupe --since 2026-12-17
```

- **Um dia por vez** ([`fleet/daily.py`](../../fleet/daily.py)): cada um vai da semeadura ao banco antes
  de o próximo começar.
- **O dia em que o tempo acaba continua na execução seguinte** ([`fleet/halfway.py`](../../fleet/halfway.py)),
  mesmo que cada uma comece com o Redis vazio: o `--halfway` guarda num arquivo o que foi lido e o que
  falta, e nenhuma página é pedida duas vezes. Com `--verdicts-only` esse arquivo tem códigos e
  contagens, nunca o texto nem o título de uma matéria, porque vai para um branch público. Os minutos
  dele na página contam desde o primeiro início, com a espera no meio.
- **Uma falha abre uma issue** ([`scripts/daily_issue.sh`](../../scripts/daily_issue.sh)), uma por vez,
  fechada pela próxima execução que terminar bem. Um [vigia](../../.github/workflows/watchdog.yml) também
  a abre quando nenhuma execução agendada começou em 30 horas: o GitHub as atrasa, 7 h 39 min em 22/12/2026.
- **Uma página pública** ([`fleet/page.py`](../../fleet/page.py)): `python -m fleet page` a escreve a
  partir do banco, e [um workflow](../../.github/workflows/page.yml) a publica [aqui](https://pauloh7.github.io/scraping-fleet/pt.html)
  depois de cada coleta, boa ou ruim. Do diário ela só tem contagens e vereditos.
- **As tarefas mortas ganham mais uma rodada** no fim do dia, quando a falha passageira do site já
  passou. A que não era passageira morre de novo depois de um ou poucos pedidos.
- **Um dia ruim é tentado de novo** nas chamadas seguintes, até `--max-tries` execuções (3) do
  mesmo leitor: quando o código dele muda, o dia em que ele falhou ganha tentativas novas. Depois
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
[`examples/verdict_amupe_2026-12-18.json`](../../examples/verdict_amupe_2026-12-18.json). A primeira
coleta no GitHub Actions foi [iniciada à mão](https://github.com/Pauloh7/scraping-fleet/actions/runs/50882971890)
no mesmo dia: 20/12 e 19/12/2026, um domingo e um sábado, os dois `confirmed_empty`, em 65 minutos.

O diário de 21/12/2026 terminou primeiro [`suspect`](https://github.com/Pauloh7/scraping-fleet/actions/runs/51057760258), e a falha
era do leitor de PDF. Da página 100 da edição 4248 em diante, o texto sai com um byte nulo junto de cada
letra, então 150 códigos não foram vistos; e 3 códigos que matérias citam de outras edições foram tomados
por matérias. Corrigidos os dois, essa edição dá 444 códigos e, com os 2 da outra do dia, os 446
anunciados. A regra dá os mesmos códigos de antes nas edições inteiras 4246 (562) e 4247 (601)
([contagens](../../examples/pdf_codes_2026-12-22.json)).
