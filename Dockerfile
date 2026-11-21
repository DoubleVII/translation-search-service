FROM ghcr.io/astral-sh/uv:0.10.8 AS uv
FROM python:3.12-slim
COPY --from=uv /uv /usr/local/bin/uv
WORKDIR /app
ENV UV_LINK_MODE=copy UV_PYTHON_DOWNLOADS=never
COPY pyproject.toml uv.lock README.md ./
COPY src ./src
RUN uv sync --locked --no-dev --no-editable \
    && useradd --uid 10001 --create-home search \
    && mkdir /app/data && chown search:search /app/data
USER search
ENV PATH="/app/.venv/bin:$PATH" TS_HOST=0.0.0.0 TS_PORT=8080
EXPOSE 8080
CMD ["translation-search", "serve"]
