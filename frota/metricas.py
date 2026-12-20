"""Métricas Prometheus de cada worker (expostas em /metrics quando FROTA_METRICAS_PORTA > 0)."""

from prometheus_client import Counter, Gauge, Histogram

REQUISICOES = Counter(
    "frota_requisicoes_total",
    "Requisições feitas, por domínio e resultado (ok, 429, 5xx, 404, rede, outro)",
    ["dominio", "resultado"],
)
TAREFAS = Counter(
    "frota_tarefas_total",
    "Tarefas processadas, por tipo e desfecho (concluida, reagendada, morta)",
    ["tipo", "desfecho"],
)
FALHAS_LEITURA = Counter(
    "frota_falhas_leitura_total",
    "Páginas recebidas que não puderam ser lidas por inteiro, por classe de falha",
    ["tipo", "classe"],
)
LATENCIA = Histogram(
    "frota_latencia_segundos",
    "Tempo de cada requisição HTTP",
    ["dominio"],
    buckets=(0.01, 0.025, 0.05, 0.1, 0.25, 0.5, 1, 2.5, 5, 10, 20),
)
ESPERA_RITMO = Histogram(
    "frota_espera_ritmo_segundos",
    "Tempo esperando a vez no domínio antes da requisição",
    ["dominio"],
    buckets=(0, 0.01, 0.05, 0.1, 0.25, 0.5, 1, 2.5, 5, 10),
)
PENDENTES = Gauge("frota_fila_pendentes", "Tarefas que faltam na frota toda (stream + agendadas)")
INTERVALO = Gauge(
    "frota_intervalo_dominio_segundos", "Intervalo adaptativo atual entre requisições ao domínio", ["dominio"]
)
