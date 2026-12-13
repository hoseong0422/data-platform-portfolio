"""GitHub REST 읽기 전용 클라이언트.

ContextHub 는 GitHub 에 아무것도 쓰지 않는다 (synthesis.md §5 "PR 에 흔적을 남기지 않는다").
그래서 이 모듈에는 GET 만 있다. 토큰도 읽기 전용 fine-grained PAT 를 전제로 한다.
"""

from __future__ import annotations

from typing import Any

import httpx

from .config import settings
from .extract import FileChange

# 리뷰가 없는 레포라도 대형 PR(#438: 687줄) 의 patch 는 크다. 에이전트는 파일별로 다시 꺼내 볼 수 있다
_MAX_FILES = 300


class GitHub:
    def __init__(self, token: str | None = None, api: str | None = None) -> None:
        self._client = httpx.AsyncClient(
            base_url=api or settings.github_api,
            headers={
                "Authorization": f"Bearer {token or settings.resolved_github_token}",
                "Accept": "application/vnd.github+json",
                "X-GitHub-Api-Version": "2022-11-28",
            },
            timeout=30.0,
        )

    async def aclose(self) -> None:
        await self._client.aclose()

    async def _get(self, path: str, **params: Any) -> Any:
        r = await self._client.get(path, params=params or None)
        r.raise_for_status()
        return r.json()

    async def repo(self, full_name: str) -> dict[str, Any]:
        return await self._get(f"/repos/{full_name}")

    async def closed_pulls(self, full_name: str, page: int = 1) -> list[dict[str, Any]]:
        """updated 내림차순. 머지는 updated_at 을 갱신하므로 커서 이후 머지를 놓치지 않는다."""
        return await self._get(
            f"/repos/{full_name}/pulls", state="closed", sort="updated", direction="desc", per_page=50, page=page
        )

    async def pull(self, full_name: str, number: int) -> dict[str, Any]:
        return await self._get(f"/repos/{full_name}/pulls/{number}")

    async def pull_files(self, full_name: str, number: int) -> list[FileChange]:
        files: list[FileChange] = []
        page = 1
        while len(files) < _MAX_FILES:
            batch = await self._get(f"/repos/{full_name}/pulls/{number}/files", per_page=100, page=page)
            files += [
                FileChange(f["filename"], f["status"], f.get("additions", 0), f.get("deletions", 0), f.get("patch"))
                for f in batch
            ]
            if len(batch) < 100:
                break
            page += 1
        return files

    async def pull_commits(self, full_name: str, number: int) -> list[dict[str, str]]:
        rows = await self._get(f"/repos/{full_name}/pulls/{number}/commits", per_page=100)
        return [{"sha": c["sha"], "message": c["commit"]["message"]} for c in rows]

    async def file_at(self, full_name: str, path: str, ref: str) -> str:
        r = await self._client.get(
            f"/repos/{full_name}/contents/{path}",
            params={"ref": ref},
            headers={"Accept": "application/vnd.github.raw+json"},
        )
        r.raise_for_status()
        return r.text
