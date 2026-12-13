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
    # 하나의 Redis를 여러 MCP가 공유할 때 키 충돌을 막는 서버별 prefix.
    # 반드시 MCP마다 서로 다른 값이어야 한다 — 같은 값을 쓰면 `access:<token>`이
    # 공유되어 다른 MCP가 발급한 토큰으로 이 서버가 인증되고(교차 인증),
    # `google:<email>`이 서로 다른 scope의 토큰으로 덮어써진다.
    redis_key_prefix: str = "mcp:sheets:"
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

    # 접근 허용 정책: 지정된 공유 드라이브에 속한 spreadsheets 문서만 접근 허용.
    # 콤마/공백 구분 복수 ID. 둘 다 비어 있으면 제한 없음(개방).
    allowed_drive_ids: str = ""
    blocked_drive_ids: str = ""
    # 파일 경로를 지정하면 해당 파일 내용이 env 값보다 우선(ConfigMap 볼륨 마운트 등 핫리로드용).
    allowed_drive_ids_file: str = ""
    blocked_drive_ids_file: str = ""
    # 허용/차단 목록 재해석 캐시 TTL(초). 파일 변경이 이 주기 내에 반영됨.
    drive_policy_cache_ttl: int = 30
    # 사용자별 예외 정책 파일(JSON). 비우거나 파일이 없으면 예외 없음(fail-closed).
    # 형식·판정 규칙은 access_policy.py / docs/user-exception-policy-design.md 참고.
    drive_exception_policy_file: str = ""

    # MCP SDK DNS rebinding 방어용 Host 화이트리스트 (쉼표 구분). localhost/127.0.0.1은 항상 허용됨.
    # 프로덕션 도메인(예: google-sheets-mcp.ax.example.com)을 ALLOWED_HOSTS env로 주입.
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


settings = Settings()
