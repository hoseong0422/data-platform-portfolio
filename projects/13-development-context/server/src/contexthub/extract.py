"""PR 에서 결정적으로 뽑는 것들 — LLM 을 쓰지 않는다.

docs/redesign/pr-analysis-airflow-dags.md §3·§4 / 2026-10-30 결정:
- 작업 키는 제목·본문·브랜치명에 **명시된 것만**. 같은 작성자·같은 파일 기반 추론 연결은 하지 않는다.
- 되돌림 연결은 되돌림 표현과 `#N` 이 **같은 줄**에 있을 때만. 키워드만 있는 "복구" 는 장애 복구일 수
  있어(#409·#390) 연결하지 않고 에이전트의 판단 재료로만 남긴다.
"""

from __future__ import annotations

import re
from collections.abc import Iterable
from dataclasses import dataclass, field


@dataclass
class FileChange:
    path: str
    status: str
    additions: int = 0
    deletions: int = 0
    patch: str | None = None


@dataclass
class PullData:
    number: int
    title: str
    body: str
    head_ref: str
    files: list[FileChange] = field(default_factory=list)


# ------------------------------------------------------------- 작업 키
def work_item_keys(pr: PullData, projects: Iterable[str]) -> list[tuple[str, str]]:
    """[(TICKET, source)] — 같은 키는 title > body > branch 순으로 먼저 나온 출처만 남긴다."""
    found: dict[str, str] = {}
    for proj in projects:
        # 관측된 표기: PROJ-1234, proj-1234, "Proj 1234 z006", TICKET-y004
        pat = re.compile(rf"(?<![A-Za-z]){re.escape(proj)}[-_ ]?(\d{{2,}})", re.I)
        for source, text in (("title", pr.title), ("body", pr.body), ("branch", pr.head_ref)):
            for m in pat.finditer(text or ""):
                found.setdefault(f"{proj.upper()}-{m.group(1)}", source)
    return sorted(found.items())


# ------------------------------------------------------------- 되돌림
_REVERT_WORDS = re.compile(r"되돌|원복|롤백|철회|revert", re.I)
_PR_REF = re.compile(r"(?<![\w/])#(\d+)\b")
_GITHUB_REVERT = re.compile(r"^Reverts [\w.-]+/[\w.-]+#(\d+)", re.M)


def revert_targets(pr: PullData) -> list[int]:
    targets: set[int] = {int(n) for n in _GITHUB_REVERT.findall(pr.body or "")}
    for line in [pr.title, *(pr.body or "").splitlines()]:
        if _REVERT_WORDS.search(line):
            targets.update(int(n) for n in _PR_REF.findall(line))
    return sorted(t for t in targets if t < pr.number)


# ------------------------------------------------------------- 데이터 자산
# 레포마다 규칙이 다르다 (design.md D-30). 백틱 속 `a.b.c` 가 airflow-dags 에서는 BigQuery 테이블이지만
# platform-repo 에서는 파일 이름·예시 값이라, 한 규칙으로 읽으면 #711 처럼 가짜 테이블이 붙는다.
#   dag      airflow-dags: dags/prd/<CODE>_<name>.py, config/<CODE>_*.yml, schemas/<CODE>/, sql/<CODE>/
#   bq_table airflow-dags: 본문·추가된 줄의 `project.dataset.table`
#   module   그 외 레포: 바뀐 파일의 최상위 디렉토리 (contexthub, vector, bigquery-mcp …)
_DAG_SEGMENT = re.compile(r"^([A-Z]\d{3}(?:-\d+)?)(?:_|$)")
_BQ_TABLE = re.compile(r"`([a-z][a-z0-9-]{4,29})\.([A-Za-z_]\w*)\.([A-Za-z_]\w*)`")
# 테이블 이름처럼 보이는 파일 이름 (secrets.env.example 등)
_FILE_SUFFIX = {"example", "md", "py", "yml", "yaml", "json", "sql", "txt", "toml", "lock", "sh", "cfg", "ini", "env"}
DEFAULT_ASSET_KINDS = ("module",)


def _example_file(path: str) -> bool:
    """테스트·문서는 설명용 예시 값이 섞여 있어 테이블 추출에서 뺀다."""
    parts = path.split("/")
    return any(p in ("tests", "test", "docs", "spike") for p in parts[:-1]) or path.endswith(".md")


def assets(pr: PullData, kinds: Iterable[str] = ("dag", "bq_table")) -> list[tuple[str, str]]:
    kinds = set(kinds)
    out: set[tuple[str, str]] = set()
    texts = [pr.body or ""] if "bq_table" in kinds else []
    for f in pr.files:
        segs = f.path.split("/")
        if "dag" in kinds:
            out.update(("dag", m.group(1)) for seg in segs if (m := _DAG_SEGMENT.match(seg)))
        if "module" in kinds and len(segs) > 1 and not segs[0].startswith("."):
            out.add(("module", segs[0]))
        if "bq_table" in kinds and f.patch and not _example_file(f.path):
            texts.append("\n".join(l[1:] for l in f.patch.splitlines() if l.startswith("+")))
    for t in texts:
        for m in _BQ_TABLE.finditer(t):
            if m.group(3).lower() not in _FILE_SUFFIX:
                out.add(("bq_table", ".".join(m.groups())))
    return sorted(out)


# ------------------------------------------------------------- PR URL (hook·폴러 공용)
def pr_url_pattern(host: str) -> re.Pattern[str]:
    return re.compile(rf"https://{re.escape(host)}/([\w.-]+/[\w.-]+)/pull/(\d+)")
