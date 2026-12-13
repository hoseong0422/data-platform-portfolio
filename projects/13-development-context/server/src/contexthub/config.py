"""설정. 비밀값은 Secret(deploy/secrets.env), 나머지는 helm values 의 CONTEXTHUB_* 환경변수로 들어온다."""

from __future__ import annotations

import logging
import shutil
import subprocess
from functools import cached_property
from pathlib import Path

from pydantic import AliasChoices, Field
from pydantic_settings import BaseSettings, SettingsConfigDict

log = logging.getLogger(__name__)


class Settings(BaseSettings):
    model_config = SettingsConfigDict(env_prefix="CONTEXTHUB_", extra="ignore")

    host: str = "0.0.0.0"
    # CONTEXTHUB_PORT 가 아니라 CONTEXTHUB_HTTP_PORT 로 받는다. 쿠버네티스는 Service `contexthub` 에 대해
    # CONTEXTHUB_PORT=tcp://<ClusterIP>:8765 를 주입하므로 이름이 겹치면 기동에 실패한다 (2026-10-30 첫 배포)
    port: int = Field(8765, validation_alias=AliasChoices("CONTEXTHUB_HTTP_PORT"))
    # 인증 없는 경로는 127.0.0.1(=kubectl port-forward, 운영 점검)에서 온 요청만 받는다. 이 클러스터는
    # NetworkPolicy 를 적용하지 않아(애드온 비활성) 앱이 직접 막는다 (D-26). 원격은 /v1·/mcp 가 Google ID 토큰,
    # /ui 가 Google 로그인 세션으로 스스로 인증한다 (D-31·D-33·D-37)
    loopback_only: bool = True
    log_level: str = "INFO"
    data_dir: Path = Path("./data")

    # --- 비밀값: deploy/secrets.env 의 이름 그대로 받는다
    # ANTHROPIC_API_KEY 는 SDK 가 환경변수에서 직접 읽으므로 여기 두지 않는다.
    slack_bot_token: str = Field("", validation_alias=AliasChoices("SLACK_BOT_TOKEN", "CONTEXTHUB_SLACK_BOT_TOKEN"))
    slack_app_token: str = Field("", validation_alias=AliasChoices("SLACK_APP_TOKEN", "CONTEXTHUB_SLACK_APP_TOKEN"))
    github_token: str = Field("", validation_alias=AliasChoices("GITHUB_TOKEN", "CONTEXTHUB_GITHUB_TOKEN"))

    # --- GitHub. 호스트·API 를 하드코딩하지 않는다 (enterprise-migration.md R1·R2)
    github_host: str = "github.com"
    github_api: str = "https://api.github.com"
    repos: list[str] = ["example-org/airflow-dags"]
    poll_interval_sec: int = 120
    # 레포별 작성자 제한 (design.md D-51). 여기 있는 레포는 이 GitHub 로그인이 올린 PR 만 수집한다.
    # 여러 팀이 함께 쓰는 레포(k8s-manifests)에서 이 서비스를 쓰지 않는 사람의 PR 까지 맥락으로
    # 공개하지 않기 위해서다. 없는 레포는 작성자와 상관없이 전부 수집한다
    repo_authors: dict[str, list[str]] = {}

    def collects_author(self, repo: str, login: str | None) -> bool:
        allowed = self.repo_authors.get(repo)
        if allowed is None:
            return True
        return bool(login) and login.lower() in {a.lower() for a in allowed}

    # --- 추출 규칙
    jira_projects: list[str] = ["PROJ"]

    # --- 에이전트 (synthesis.md §5: claude-opus-5-5)
    agent_model: str = "claude-opus-5-5"
    agent_effort: str = "high"
    agent_max_tokens: int = 16000
    agent_max_turns: int = 8

    # --- Slack. github_login → Slack user id. 비밀이 아니므로 values 로 관리한다
    people: dict[str, str] = {}

    # --- 요청자 확인 (D-31). 회사 Google 계정 이메일 → GitHub 로그인
    allowed_domain: str = "example.com"
    github_logins: dict[str, str] = {}
    # 허용할 ID 토큰 audience. 기본은 gcloud CLI 의 공개 OAuth 클라이언트 ID —
    # `gcloud auth print-identity-token` 이 사용자 계정으로 발급한 토큰의 aud 다 (내부 자산 ID 가 아니다)
    id_token_audiences: list[str] = ["CLIENT_ID.apps.googleusercontent.com"]

    # 세션 발췌 보관 (trigger-hitl.md §3, D-53). 머지된 PR 은 머지 시점(백필처럼 머지 뒤에 받았으면 받은 시점)부터
    # excerpt_ttl_days, 머지 전·머지 없이 닫힌 PR 은 받은 시점부터 excerpt_unmerged_ttl_days 가 지나면 지운다
    excerpt_ttl_days: int = 7
    excerpt_unmerged_ttl_days: int = 30
    # 조회 기록(누가·무엇을 찾았나) 보관 기간 (D-42)
    usage_retention_days: int = 180

    # --- UI (0.4.0, D-33). Google 로그인 — OAuth 클라이언트는 비밀값(Secret), 공개 URL 은 values
    google_oauth_client_id: str = Field("", validation_alias=AliasChoices("GOOGLE_OAUTH_CLIENT_ID"))
    google_oauth_client_secret: str = Field("", validation_alias=AliasChoices("GOOGLE_OAUTH_CLIENT_SECRET"))
    session_secret: str = ""          # CONTEXTHUB_SESSION_SECRET — 세션 쿠키 서명 키
    # 로그인 콜백을 돌려받을 주소. OAuth 클라이언트에 `<public_url>/auth/callback` 이 등록돼 있어야 한다
    public_url: str = "http://localhost:8765"

    @property
    def ui_enabled(self) -> bool:
        return bool(self.google_oauth_client_id and self.google_oauth_client_secret and self.session_secret)

    # 머지 맥락을 작성자 DM 으로 확인받을지. 기본은 끔 — 머지 즉시 공개한다
    # (synthesis.md §5, 2026-11-01). 켜면 0.2.x 의 DM 승인 흐름으로 돌아간다
    dm_enabled: bool = False

    # --- Slack 스레드 수집 미리보기 (0.8.0, D-41). 봇이 초대된 공개 채널만 읽는다 (bot scope channels:read·history).
    # 맥락으로 공개하지 않고 수집 대상자만 /ui/slack 에서 본다
    slack_collect_enabled: bool = False
    # 이 사람들이 참여한 스레드만 요약한다. 비우면 people 전체. people 에 Slack id 가 있어야 한다
    slack_collect_logins: list[str] = []
    slack_collect_hour_kst: int = 7          # 매일 이 시각(KST)에 돈다
    # 이 기간에 시작한 스레드를 훑어 새 답글이 생긴 것을 다시 요약한다. 그보다 오래된 스레드의 새 답글은 놓친다
    slack_collect_lookback_days: int = 14
    slack_summary_effort: str = "medium"
    # 버린 스레드를 휴지통에 두는 기간. 지나면 지운다 (D-47)
    slack_trash_days: int = 7

    @property
    def slack_targets(self) -> dict[str, str]:
        """수집 대상자 github_login → Slack user id."""
        if not self.slack_collect_logins:
            return dict(self.people)
        want = {x.lower() for x in self.slack_collect_logins}
        return {k: v for k, v in self.people.items() if k.lower() in want}

    # 레포별 자산 규칙 (design.md D-30). 목록에 없는 레포는 module(최상위 디렉토리)
    asset_rules: dict[str, list[str]] = {"example-org/airflow-dags": ["dag", "bq_table"]}

    def asset_kinds(self, repo: str) -> list[str]:
        from .extract import DEFAULT_ASSET_KINDS

        return self.asset_rules.get(repo, list(DEFAULT_ASSET_KINDS))

    @property
    def db_path(self) -> Path:
        return self.data_dir / "contexthub.db"

    @property
    def slack_enabled(self) -> bool:
        return bool(self.slack_bot_token and self.slack_app_token)

    @cached_property
    def resolved_github_token(self) -> str:
        """Secret 이 없으면 로컬 개발용으로 `gh auth token` 을 쓴다 (클러스터에는 gh 가 없다)."""
        if self.github_token:
            return self.github_token
        if shutil.which("gh"):
            out = subprocess.run(["gh", "auth", "token", "-h", self.github_host], capture_output=True, text=True)
            if out.returncode == 0 and out.stdout.strip():
                log.info("GITHUB_TOKEN 없음 — 로컬 gh 자격증명 사용")
                return out.stdout.strip()
        return ""


settings = Settings()
