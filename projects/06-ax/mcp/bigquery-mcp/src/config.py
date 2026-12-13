from pathlib import Path

from pydantic import Field
from pydantic_settings import BaseSettings, SettingsConfigDict

_BASE_DIR = Path(__file__).resolve().parent.parent


class Settings(BaseSettings):
    model_config = SettingsConfigDict(
        # .env.local이 있으면 .env 위에 덮어씀(둘 다 있는 키는 .env.local 값이 우선) —
        # 공용 로컬 설정(.env)은 그대로 두고 실험적/개인 값만 .env.local에 얹기 위함.
        env_file=(
            str(_BASE_DIR / "test" / ".env"),
            str(_BASE_DIR / "test" / ".env.local"),
        ),
        env_file_encoding="utf-8",
        extra="ignore",
    )

    google_client_id: str = ""
    google_client_secret: str = ""
    oauth_redirect_uri: str = ""
    # MCP OAuth 클라이언트가 등록할 수 있는 callback URI allowlist.
    # 현재는 Claude의 고정 백엔드 callback만 기본 허용한다.
    allowed_oauth_redirect_uris: str = (
        "https://claude.ai/api/mcp/auth_callback,"
        "https://claude.com/api/mcp/auth_callback"
    )
    token_store_type: str = "memory"  # "memory" | "redis"
    redis_url: str = "redis://localhost:6379"
    # 하나의 Redis를 여러 MCP가 공유할 때 키 충돌을 막는 서버별 prefix.
    # 반드시 MCP마다 서로 다른 값이어야 한다 — 같은 값을 쓰면 `access:<token>`이
    # 공유되어 다른 MCP가 발급한 토큰으로 이 서버가 인증되고(교차 인증),
    # `google:<email>`이 서로 다른 scope의 토큰으로 덮어써진다.
    redis_key_prefix: str = "mcp:bigquery:"
    # MCP 서버가 발급하는 access/refresh token의 저장소 TTL(초). 1 이상이어야 한다.
    access_token_ttl_seconds: int = Field(default=60 * 60, ge=1)
    refresh_token_ttl_seconds: int = Field(default=3 * 24 * 60 * 60, ge=1)
    port: int = 8080
    env: str = "production"  # "local" | "production"

    # --- 감사 이벤트 Kafka REST 발행 (audit_publisher.py) ---
    # 기본 off — 로컬/테스트에서 운영 topic을 오염시키지 않도록 명시적으로 켜야 한다.
    # stdout 로그가 1차 기록이므로 off여도 접속기록은 남는다.
    kafka_audit_enabled: bool = False
    kafka_rest_url: str = "https://applog.data.prd.example.com"
    # 3개 MCP가 같은 topic을 공유한다 — 구분은 레코드의 service 필드로 한다.
    kafka_rest_topic: str = "mcp_logs"
    # 도구 호출 경로를 오래 붙잡지 않도록 짧게 둔다(발행은 fire-and-forget이지만
    # 커넥션이 오래 매달려 있으면 종료 시 drain이 지연된다).
    kafka_rest_timeout: float = Field(default=3.0, gt=0)

    # --- 인증 모드 ---
    #   "oauth" - 사용자 OAuth(bigquery scope) 자격증명으로 BQ 직접 접근 (per-user IAM).
    #   "dwd"   - Domain-Wide Delegation. 로그인은 신원 확인(openid/email)에만 쓰고,
    #             BQ 호출은 서버가 보유한 서비스 계정이 해당 사용자를 위임(impersonate)해서
    #             수행한다. 사용자별 BigQuery IAM 차등 권한은 그대로 유지된다(flat SA와 다름).
    #             GWS(Google Workspace) 관리자 콘솔에 도메인 전체 위임 설정이 선행되어야 한다.
    auth_mode: str = "oauth"  # "oauth" | "dwd"
    # DWD 위임원 credentials 획득 방식은 아래 두 값 중 어느 쪽이 채워져 있는지로 정해진다
    # (auth.py의 _get_dwd_credentials_factory 참고). 키가 있으면 키 방식이 우선한다.
    #
    # 1) 키 방식(로컬 테스트용): 위임원 서비스 계정의 키 JSON 원문(Secret으로 주입).
    #    이 키는 도메인 내 모든 사용자를 사칭할 수 있는 마스터 자격증명이므로 유출 시 피해가
    #    개별 사용자 OAuth 토큰 유출보다 크다 — Secret 접근 통제를 반드시 별도로 강화할 것.
    dwd_service_account_key_json: str = ""
    # 2) Workload Identity 방식(GKE용, 키리스): 위임원 서비스 계정 이메일만 지정하면 파드가
    #    바인딩된 GSA(ambient credentials)로 IAM Credentials API(signJwt)를 통해 원격 서명한다.
    #    이 GSA에 roles/iam.serviceAccountTokenCreator를 자기 자신에게 바인딩해야 한다.
    dwd_target_principal: str = ""
    # 로그인 허용 Google Workspace 도메인 (userinfo 의 hd 클레임으로 검증).
    # DWD 모드에서는 신원 확인이 곧 "누구를 사칭할지"를 결정하므로 이 검증이 사실상
    # 유일한 방어선이다 — 비워두면 검증을 생략하니 DWD 모드에서는 반드시 설정할 것.
    allowed_domain: str = ""

    # --- BigQuery 접근 제어 ---
    # 쉼표 구분 허용 프로젝트 목록. 비어 있으면 모든 접근 차단(fail-closed).
    allowed_project_ids: str = ""
    # 쉼표 구분 허용 데이터셋. "project.dataset" 또는 "dataset" 형식.
    # 비우면 데이터셋 단위 제한 없이 프로젝트 + BigQuery IAM에 위임.
    allowed_dataset_ids: str = ""
    # 쉼표 구분 차단 데이터셋. "project.dataset" 또는 "dataset" 형식. allowed_dataset_ids보다
    # 항상 우선한다 — 프로젝트가 허용됐어도 이 목록의 데이터셋은 무조건 차단(다른 서비스
    # 전용 데이터셋을 같은 프로젝트 안에서 예외적으로 숨길 때 사용).
    disallowed_dataset_ids: str = ""
    # 쿼리 실행 리전. job location은 참조 데이터셋의 리전과 일치해야 한다.
    # 비워두면(권장) BigQuery가 참조 테이블을 보고 리전을 자동 판별한다.
    # 모든 데이터셋이 단일 리전에 있을 때만 고정값 지정 (다중 리전이면 깨짐).
    default_location: str = ""
    # 쿼리당 최대 처리 바이트 상한(비용/안전 가드). 0 = 무제한.
    query_max_bytes_billed: int = 0
    # execute_sql 기본 최대 반환 행 수.
    query_max_rows: int = 1000
    # dry-run 예상 비용 산출용 온디맨드 분석 단가(USD/TiB). 0이면 비용 계산을 생략하고
    # 스캔량만 반환한다. 리전별 단가 차이·정액(capacity) 요금제·월 1TiB 무료 제공량은
    # 반영하지 않으므로 결과는 어디까지나 참고값이다.
    query_price_per_tib_usd: float = 6.25

    # MCP SDK DNS rebinding 방어용 Host 화이트리스트 (쉼표 구분). localhost/127.0.0.1은 항상 허용됨.
    # 프로덕션 도메인(예: bigquery-mcp.ax.example.com)을 ALLOWED_HOSTS env로 주입.
    allowed_hosts: str = ""

    @property
    def allowed_hosts_list(self) -> list[str]:
        return [h.strip() for h in self.allowed_hosts.split(",") if h.strip()]

    def get_oauth_redirect_uri(self) -> str:
        """OAUTH_REDIRECT_URI가 설정되어 있으면 그대로 사용, local이면 localhost 기본값.

        production에서 이 값이 비어 있으면 예외를 던져 기동을 실패시킨다(fail-fast).
        과거엔 여기서 "https://claude.ai/api/mcp/auth_callback"으로 조용히 대체했으나,
        그 경로는 Google 인증 코드가 우리 서버의 /oauth/callback(PKCE code_verifier
        대조가 실제로 일어나는 지점)을 거치지 않고 클라이언트에 그대로 노출되게 만들어
        PKCE 검증을 무력화한다. 설정 누락을 조용한 보안 저하로 흡수하지 않기 위해
        기동 시점에 바로 드러낸다.
        """
        if self.oauth_redirect_uri:
            return self.oauth_redirect_uri
        if self.env == "local":
            return f"http://localhost:{self.port}/oauth/callback"
        raise RuntimeError(
            "OAUTH_REDIRECT_URI가 설정되지 않았습니다. production에서는 반드시 이 "
            "서버 자신의 /oauth/callback URL(예: https://<host>/oauth/callback)로 "
            "설정해야 합니다."
        )

    @property
    def allowed_oauth_redirect_uri_list(self) -> list[str]:
        return [
            uri.strip()
            for uri in self.allowed_oauth_redirect_uris.split(",")
            if uri.strip()
        ]

    def allowed_projects(self) -> list[str]:
        return [x.strip() for x in self.allowed_project_ids.split(",") if x.strip()]

    def allowed_datasets(self) -> list[str]:
        return [x.strip() for x in self.allowed_dataset_ids.split(",") if x.strip()]

    def disallowed_datasets(self) -> list[str]:
        return [x.strip() for x in self.disallowed_dataset_ids.split(",") if x.strip()]

    def default_project(self) -> str:
        """allowlist의 첫 프로젝트를 기본 빌링/조회 프로젝트로 사용."""
        projs = self.allowed_projects()
        return projs[0] if projs else ""


settings = Settings()
