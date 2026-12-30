FROM python:3.12-slim-bookworm
RUN apt-get update && apt-get install -y --no-install-recommends ffmpeg ca-certificates \
    && rm -rf /var/lib/apt/lists/*
COPY --from=ghcr.io/astral-sh/uv:0.13.0 /uv /usr/local/bin/uv
WORKDIR /app
COPY pyproject.toml uv.lock ./
RUN uv sync --locked --no-dev --no-cache
COPY roamgate ./roamgate
ENV DATA_DIR=/data LIBRARY_DIR=/music PYTHONDONTWRITEBYTECODE=1
EXPOSE 4534
CMD ["/app/.venv/bin/python", "-m", "roamgate"]
