# Two images from one file. The default, the last stage, has no browser. `--target browser` adds
# Chromium, for the workers of the browser lane (fleet/queue.py): 1.1 GB against about 290 MB, so
# only those workers pay for it.
FROM python:3.12-slim AS base

WORKDIR /app
ENV PYTHONUNBUFFERED=1 PIP_NO_CACHE_DIR=1

# Only pyproject.toml here: this layer installs the dependencies it lists and is rebuilt only
# when they change. The code runs from /app, copied below.
COPY pyproject.toml ./
RUN pip install .
RUN useradd --create-home fleet


FROM base AS browser
ENV PLAYWRIGHT_BROWSERS_PATH=/opt/browsers FLEET_LANES=browser
# Chromium without a window, and the libraries it links to. libatomic1 is for the Node that
# Playwright brings, which the slim image cannot run without it.
RUN pip install ".[browser]" \
    && apt-get update && apt-get install -y --no-install-recommends libatomic1 \
    && playwright install --with-deps --only-shell chromium && rm -rf /var/lib/apt/lists/*
COPY fleet ./fleet
USER fleet
CMD ["python", "-m", "fleet", "worker"]


FROM base AS light
ENV FLEET_LANES=http
COPY fleet ./fleet
COPY target_site ./target_site
USER fleet
CMD ["python", "-m", "fleet", "worker"]
