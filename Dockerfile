FROM python:3.12-slim

WORKDIR /app
ENV PYTHONUNBUFFERED=1 PIP_NO_CACHE_DIR=1 PLAYWRIGHT_BROWSERS_PATH=/opt/browsers

# Only pyproject.toml here: this layer installs the dependencies it lists and is rebuilt only
# when they change. The code runs from /app, copied below.
COPY pyproject.toml ./
RUN pip install .
# For the sources that need a browser: Chromium without a window, and the libraries it links to.
# It only starts when a task asks for it.
# (libatomic1 is for the Node that Playwright brings, which the slim image cannot run without it.)
RUN apt-get update && apt-get install -y --no-install-recommends libatomic1 \
    && playwright install --with-deps --only-shell chromium && rm -rf /var/lib/apt/lists/*

COPY fleet ./fleet
COPY target_site ./target_site

RUN useradd --create-home fleet
USER fleet

CMD ["python", "-m", "fleet", "worker"]
