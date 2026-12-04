# syntax=docker/dockerfile:1.7

FROM python:3.12-slim-bookworm AS base

ARG DEBIAN_FRONTEND=noninteractive

RUN apt-get update \
    && apt-get install -y --no-install-recommends \
       ca-certificates osmium-tool \
    && rm -rf /var/lib/apt/lists/*

WORKDIR /app
COPY requirements.txt /app/requirements.txt
RUN python -m pip install --no-cache-dir --requirement /app/requirements.txt

COPY overpass_nextgen /app/overpass_nextgen

ENV PYTHONUNBUFFERED=1

FROM base AS worker
ENTRYPOINT ["python", "-m", "overpass_nextgen.worker"]

FROM base AS shim
EXPOSE 8080
ENTRYPOINT ["uvicorn", "overpass_nextgen.shim.main:app", "--host", "0.0.0.0", "--port", "8080"]
