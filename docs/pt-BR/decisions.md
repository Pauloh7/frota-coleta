[← README](../../README.pt-BR.md)

# Decisões técnicas

O que foi escolhido, o que ficou de fora e quanto custa. Os números estão em
[Medições](measurements.md).

## Um só ritmo por site para a frota inteira, guardado no Redis

O site vê requisições, não workers. Se cada worker tivesse o seu limite, passar de 1 para 8 multiplicaria a
pressão sobre o site por 8, e o diário
[bloqueia quem pede demais](sigpub.md#o-site-limita-por-volume-e-responde-429-sem-prazo).
Por isso, antes de cada requisição o worker pega uma chave daquele site no Redis
([`fleet/pacing.py`](../../fleet/pacing.py)), e um 429 visto por um desacelera todos.

**O custo:** duas ou mais idas ao Redis por requisição, e mais workers não deixam um site mais rápido. É de
propósito, e foi [medido](measurements.md#mais-workers-22122026).

## Redis Streams para a fila

O ritmo já precisa de um lugar que todos os workers compartilhem, então a fila usa o mesmo, em vez de um
segundo servidor. Os streams guardam quem pegou cada tarefa e há quanto tempo, e é isso que entrega a outro
worker a tarefa de um que morreu.

- **Celery:** o `rate_limit` dele é
  [por instância de worker, não global](https://docs.celeryq.dev/en/stable/userguide/tasks.html#Task.rate_limit),
  e o ritmo compartilhado é o centro deste projeto. Ele teria de ser escrito de qualquer jeito.
- **Kafka:** mais um servidor para manter, para uma fila que teve cerca de 800 tarefas num dia do diário e
  milhares no maior teste.

**O custo:** a reserva, a renovação, as novas tentativas e as tarefas mortas são código deste repositório, com
[os testes delas](tests.md), e não de uma biblioteca que outros mantêm. E o Redis é um ponto único: sem ele
a frota para ([limitações](limitations.md)).

## O worker escolhe o site, depois a tarefa

Na versão 1.0.0 a vaga pegava a próxima tarefa do stream e só então esperava a vez do site dela. Com 8 workers em
32 sites, as vagas passavam [de 62% a 65% do tempo](measurements.md#mais-workers-22122026) esperando, e um site em
pausa por um 429 podia prender todas. Agora cada site tem a lista das suas tarefas, e o worker pega do site que
está livre há mais tempo. Com 8 vagas por worker, 8 workers foram de 91 para 290 requisições por segundo.

As tarefas continuam num stream só, e apenas a escolha mudou. Então o autoscaler ainda lê um número, e a tarefa de
um worker morto volta como antes. A vez continua sendo pega antes de cada requisição, então escolher errado custa
uma espera, e nunca uma requisição a mais.

**O custo:** sem trabalho na fila, o worker pergunta ao Redis a cada 50 ms no máximo, em vez de ser acordado. E uma
tarefa que entrasse no stream sem entrar na lista do site dela nunca rodaria, então há uma entrada só, e
[um teste](tests.md) que confere isso depois de cada uma de 150 operações sorteadas.

## Sem Scrapy

A documentação do Scrapy diz que ele
[não traz recurso pronto para coleta distribuída](https://docs.scrapy.org/en/latest/topics/practices.html#distributed-crawls),
e aqui a distribuição é o projeto: fila, ritmo compartilhado e um veredito sobre o que vários workers fizeram.
Para um site só, numa máquina só, o Scrapy daria menos código para manter.

## A página é lida por inteiro ou é erro

Um leitor que pega o que acha transforma um layout novo numa lista menor, e ninguém é avisado. Aqui, uma
estrutura desconhecida, uma linha que falta ou um campo vazio param a tarefa, com o motivo, e a execução não
sai `ok`.

**O custo:** uma mudança inofensiva no site também para a coleta até alguém olhar. Em 20/12/2026, um rótulo de
edição nunca visto, `4246a extraordinária`,
[matou quatro listagens](measurements.md#medido-em-20122026). A outra escolha eram quatro entidades com menos
matérias e nenhum aviso.

## O veredito compara contagens de lugares diferentes

O total do próprio site pode errar do mesmo jeito que a listagem dele. Quando há uma segunda fonte (o PDF do
diário, a planilha do portal da Carolina do Norte), os ids dela também têm de ser os mesmos.

**O custo:** mais requisições e mais código por fonte. A Crossref não tem segunda fonte, e
[a página dela diz isso](crossref.md).

## Navegador só para o que precisa dele

A listagem da Carolina do Norte só aparece num navegador. Essas tarefas vão para uma faixa própria, com imagem
própria: 1,12 GB, contra 286 MB da leve. Os detalhes e os anexos do mesmo portal vão por HTTP puro.

**O custo:** duas imagens e dois deployments para manter.

## O KEDA escala pelo trabalho que falta, não pela CPU

O worker passa a maior parte do tempo esperando um site, então a CPU dele diz pouco sobre quanto trabalho há.
O tamanho da fila diz, e também permite zero workers quando não há nenhum.

**O custo:** mais um componente no cluster. E dois gatilhos, porque as tarefas que esperam nova tentativa não
estão no stream: só com o primeiro, uma execução cujas últimas tarefas estavam todas esperando ficou em zero
workers.

## GitHub Actions para a coleta diária, não um cluster

É grátis para repositório público, e o resultado e o log são públicos. O Kubernetes é testado no CI e está
ali para um volume maior; um site a um pedido a cada 10 s não precisa dele.

**O custo:** o horário não é exato: em 22/12/2026, a execução marcada para 04:37 foi
[criada às 12:16](limitations.md).

## Com 100 vezes o volume

As partes que eu mudaria, na ordem em que espero que pesem. Nada disto foi construído nem testado.

1. **Redis com réplica e troca automática**, porque hoje ele é um ponto único.
2. **Todas as páginas cruas num armazenamento de objetos.** Hoje só são guardadas as que um leitor recusou, no
   Redis e enquanto a execução existir (`fleet reread`). Guardar todas permitiria também reler o que foi lido errado.
3. **Itens no banco durante a execução.** Hoje eles ficam no Redis até o veredito, e a memória dele é o limite
   de uma execução.
4. **Um dono e um alerta para cada fonte**, porque com centenas de sites sempre há algum layout mudando.
