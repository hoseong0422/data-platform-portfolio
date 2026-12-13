"""BigQuery client factory + 카탈로그 위치 상수.

두 가지 모드:
  - HTTP 멀티유저 모드: server.py 인증 미들웨어가 ContextVar(current_google_creds)에
    넣어준 사용자 OAuth Credentials 로 Client 생성 → 사용자 IAM 권한으로 조회.
  - stdio 로컬 모드: ContextVar 가 비어 있으므로 ADC 폴백.
    사전 조건: `gcloud auth application-default login` + `analytics-project.data_catalog` reader 권한.
"""
from __future__ import annotations

from functools import lru_cache

from google.cloud import bigquery

try:
    # src/ 가 sys.path 에 있을 때 (server.py / app.py / smoke test 모두 해당)
    from context import current_google_creds
except ImportError:  # discovery 패키지를 단독 import 하는 예외적 소비자 방어
    current_google_creds = None

CATALOG_PROJECT = "analytics-project"
CATALOG_DATASET = "data_catalog"
CATALOG_LOCATION = "us"


@lru_cache(maxsize=1)
def _adc_client() -> bigquery.Client:
    return bigquery.Client(project=CATALOG_PROJECT, location=CATALOG_LOCATION)


def get_client() -> bigquery.Client:
    creds = current_google_creds.get() if current_google_creds is not None else None
    if creds is not None:
        # 사용자 토큰 기반 Client 는 요청마다 생성 (사용자별로 다르므로 캐시 안 함)
        return bigquery.Client(project=CATALOG_PROJECT, location=CATALOG_LOCATION, credentials=creds)
    return _adc_client()


def catalog_table(name: str) -> str:
    return f"`{CATALOG_PROJECT}.{CATALOG_DATASET}.{name}`"
