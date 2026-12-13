FROM python:3.12-slim

RUN groupadd --gid 1000 appuser && \
    useradd --uid 1000 --gid 1000 --create-home appuser

WORKDIR /app

# requirements.txt 는 uv.lock 에서 생성된 핀 고정 파일 (갱신: uv export --no-dev --no-hashes --no-emit-project --format requirements-txt -o requirements.txt)
COPY requirements.txt .
RUN pip install --no-cache-dir -r requirements.txt

COPY src/ ./src/

RUN chown -R appuser:appuser /app

USER appuser

EXPOSE 8080

HEALTHCHECK --interval=30s --timeout=5s --start-period=10s --retries=3 \
    CMD python -c "import urllib.request; urllib.request.urlopen('http://localhost:8080/health')" || exit 1

# --proxy-headers + --forwarded-allow-ips=*: LB/Istio가 TLS 종료 후 평문 http로 전달하므로
# X-Forwarded-Proto/Host를 신뢰해야 request.base_url이 https로 잡힘.
# (미적용 시 OAuth 메타데이터 issuer가 http://로 광고되어 Claude 커넥터 등록이 실패함)
CMD ["uvicorn", "server:app", "--host", "0.0.0.0", "--port", "8080", "--app-dir", "/app/src", "--proxy-headers", "--forwarded-allow-ips", "*"]
