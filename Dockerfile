FROM python:3.12-slim

WORKDIR /app
ENV PYTHONUNBUFFERED=1 PIP_NO_CACHE_DIR=1

# Only pyproject.toml here: this layer installs the dependencies it lists and is rebuilt only
# when they change. The code runs from /app, copied below.
COPY pyproject.toml ./
RUN pip install .

COPY fleet ./fleet
COPY target_site ./target_site

RUN useradd --create-home fleet
USER fleet

CMD ["python", "-m", "fleet", "worker"]
