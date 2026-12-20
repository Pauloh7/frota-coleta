FROM python:3.12-slim

WORKDIR /app
ENV PYTHONUNBUFFERED=1 PIP_NO_CACHE_DIR=1

COPY pyproject.toml ./
RUN pip install "redis>=5" "curl_cffi>=0.7" "parsel>=1.9" "pypdf>=4" "pydantic>=2" "prometheus_client>=0.20" \
    "fastapi>=0.110" "uvicorn[standard]>=0.29"

COPY fleet ./fleet
COPY target_site ./target_site

RUN useradd --create-home fleet
USER fleet

CMD ["python", "-m", "fleet", "worker"]
