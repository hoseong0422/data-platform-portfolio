# ContextHub v2. Python 은 uv 로 관리한다.
FROM ghcr.io/astral-sh/uv:python3.12-bookworm-slim

ENV UV_COMPILE_BYTECODE=1 \
    UV_LINK_MODE=copy \
    UV_PYTHON_DOWNLOADS=never \
    PYTHONUNBUFFERED=1 \
    CONTEXTHUB_DATA_DIR=/data

WORKDIR /app

# 의존성 레이어를 소스와 분리해 캐시 적중률을 높인다
COPY pyproject.toml uv.lock ./
RUN uv sync --frozen --no-install-project --no-dev

COPY migrations ./migrations
COPY src ./src
RUN uv sync --frozen --no-dev \
 && useradd --uid 10001 --create-home app && mkdir -p /data && chown app /data

USER 10001
ENV PATH="/app/.venv/bin:$PATH"
EXPOSE 8765
CMD ["uvicorn", "contexthub.app:app", "--host", "0.0.0.0", "--port", "8765"]
