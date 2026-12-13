from pathlib import Path

from pydantic import Field
from pydantic_settings import BaseSettings, SettingsConfigDict

_BASE_DIR = Path(__file__).resolve().parent.parent


class Settings(BaseSettings):
    model_config = SettingsConfigDict(
        env_file=str(_BASE_DIR / "test" / ".env"),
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
    access_token_ttl_seconds: int = Field(default=60 * 60, ge=1)
    refresh_token_ttl_seconds: int = Field(default=3 * 24 * 60 * 60, ge=1)
    # 기존 MCP(bigquery/google-sheets)와 Redis 를 공유할 때 키 충돌을 막기 위한
    # discovery 전용 prefix (Q-Z: prefix 분리 방식 채택).
    redis_key_prefix: str = "mcp:discovery:"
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
    # 인증 모드:
    #   "oauth"           - 사용자 OAuth(bigquery scope) 자격증명으로 BQ 직접 접근 (per-user IAM).
    #   "service_account" - 신원만 OAuth(openid/email)로 확정하고, BQ 접근은 ADC
    #                       (Workload Identity SA)가 담당. bigquery scope 를 요청하지 않아
    #                       GKE egress 에서 차단되는 토큰 교환을 우회한다.
    auth_mode: str = "oauth"  # "oauth" | "service_account"
    # 로그인 허용 Google Workspace 도메인 (userinfo 의 hd 클레임으로 검증). 비우면 검증 생략.
    allowed_domain: str = "example.com"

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


settings = Settings()
