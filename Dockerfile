FROM python:3.14-slim

COPY --from=ghcr.io/astral-sh/uv:0.13.9 /uv /bin/uv

WORKDIR /app
ENV UV_PYTHON_DOWNLOADS=never \
    UV_LINK_MODE=copy \
    UV_NO_CACHE=1 \
    PATH="/app/.venv/bin:$PATH" \
    PYTHONUNBUFFERED=1

COPY pyproject.toml uv.lock README.md ./
COPY src/ src/
RUN uv sync --locked --no-dev

COPY migrations/ migrations/
COPY scripts/ scripts/
COPY tests/ tests/
RUN python scripts/make_demo_cache.py

EXPOSE 8000
CMD ["uvicorn", "arkod.api.main:app", "--host", "0.0.0.0", "--port", "8000", "--no-access-log"]
