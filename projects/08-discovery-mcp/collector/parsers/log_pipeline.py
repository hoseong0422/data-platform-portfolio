"""로그 파이프라인 리니지 조립 — Kafka 토픽 → (Logstash / Kafka Connect) → GCS·BigQuery·ES.

입력은 두 가지다.
  1. VM 설정 스냅샷 (vm_collector 가 GCS 에 매일 올리는 Logstash·Jenkins 원본)
  2. Kafka Connect REST `/connectors?expand=info&expand=status` 응답

출력은 카탈로그 staging 행이다 — 자산(kafka_topic / gcs_path / es_index / app_service)과
엣지(catalog_lineage 형식). BigQuery 자산은 만들지 않는다(BQ 수집이 소유). 엣지의 dst 로만 참조한다.

리니지 체인: service → kafka_topic → gcs_path → bq(샤드 그룹) / kafka_topic → bq / kafka_topic → es_index

레거시(Logstash·Jenkins) 조립 규칙
  - Logstash 파이프라인 1개 = kafka input 토픽들 × output 들. 조건식으로 나뉜 출력도 일단 전부 잇는다
    (metadata.conditional 로 표시).
  - Logstash file output 은 노드로 두지 않는다. (호스트, 파일 디렉터리)를 조인 키로 Jenkins 가 그
    파일을 GCS 로 올리는(cp) 액션 / BQ 로 적재하는(bq load) 액션과 잇는다.
  - Jenkins 잡은 활성(disabled=false)만 본다. VM 에서 도는 잡(execCommand)은 VM 스냅샷의
    /org/bin 스크립트를 인자와 함께 펼치고, Jenkins 에서 도는 셸 잡은 셸 본문을 그대로 펼친다.
  - 흐름 A: bq load 원본이 gs:// → gcs → bq (LOAD_FROM_GCS)
    흐름 B: bq load 원본이 로컬 파일 → 같은 파일을 GCS 로도 올리면 gcs → bq (LOAD_FROM_LOCAL),
           GCS 업로드가 없으면 topic → bq (LOAD_FROM_LOCAL)
"""
from __future__ import annotations

import fnmatch
import posixpath
import re
import shlex
import xml.etree.ElementTree as ET
from dataclasses import dataclass, field
from typing import Any, Iterable

from parsers.logstash_conf import ParseError, parse_conf

# ─────────────────────────────────────────────────────────────────────────────
# 자산 ID
# ─────────────────────────────────────────────────────────────────────────────
DEFAULT_BQ_PROJECT = "prod-project"   # bq load 가 프로젝트 없이 dataset.table 만 쓸 때
DEFAULT_KAFKA_CLUSTER = "data-prd-kafka-cluster"


def topic_id(cluster: str, topic: str) -> str:
    return f"kafka:{cluster}.{topic}"


def gcs_id(bucket: str, prefix: str) -> str:
    prefix = prefix.strip("/")
    return f"gcs:{bucket}/{prefix}/" if prefix else f"gcs:{bucket}/"


def es_id(cluster: str, index_pattern: str) -> str:
    return f"es:{cluster}.{index_pattern}"


def service_id(name: str) -> str:
    return f"service:{name}"


# 서비스가 없는 토픽의 namespace (MCP 개요의 Kafka 컨테이너 이름으로 그대로 보인다)
NAMESPACE_EXCLUDED = "excluded"      # kafka_service_map.yml exclude_topics — 일부러 서비스에 잇지 않음
NAMESPACE_UNASSIGNED = "unassigned"  # 어떤 규칙에도 안 걸림 — 규칙 보강 필요


def container_id(name: str) -> str:
    """로그를 만든 k8s 컨테이너. namespace 는 넣지 않는다 — container_name 만으로 구분한다."""
    return f"container:{name}"


def kafka_cluster_of(bootstrap: Any, host_map: dict[str, str]) -> str:
    """bootstrap_servers → 클러스터 이름. host_map 은 {호스트 접두사: 클러스터}."""
    hosts = bootstrap if isinstance(bootstrap, list) else str(bootstrap or "").split(",")
    for h in hosts:
        h = h.strip().split(":")[0]
        for prefix, cluster in host_map.items():
            if h.startswith(prefix):
                return cluster
    return DEFAULT_KAFKA_CLUSTER


def es_cluster_of(hosts: Any) -> str:
    """ES 호스트 → 클러스터 이름. 노드 번호·역할 접미사를 뗀다.
    es-ingest-node:9200 → data-prd-gce-es-g, data-prd-gce-es-logstash-host-02 → data-prd-gce-es-devops
    """
    if isinstance(hosts, list):
        hosts = hosts[0] if hosts else ""
    h = re.sub(r"^[a-z]+://", "", str(hosts or "")).split("/")[0].split(":")[0]
    h = h.split("@")[-1]
    return re.sub(r"-\d+(-[a-z]+)?$", "", h) or "unknown"


_DATE_TOKEN = re.compile(r"%\{\+[^}]*\}|\$\{timestamp\}|\{\{[^}]*\}\}")


def wildcard_dates(s: str) -> str:
    """Logstash `%{+YYYY.MM.dd}` / Connect `${timestamp}` / `{{timestamp:..}}` → `*` (연속 * 는 하나로)."""
    return re.sub(r"\*+", "*", _DATE_TOKEN.sub("*", s))


def bq_table_id(table: str, default_project: str = DEFAULT_BQ_PROJECT) -> str | None:
    """`dataset.table_*` / `proj:dataset.table` / 날짜 접미사 → 카탈로그 asset_id.

    날짜 부분이 `*` 로 펼쳐진 샤드 테이블은 카탈로그 샤드 그룹 ID(`{proj}.{ds}.{prefix}_*`)로 맞춘다.
    """
    t = table.strip().strip("'\"").split("$")[0]       # 파티션 데코레이터 제거
    t = t.replace(":", ".")
    t = re.sub(r"\*+", "*", t)
    parts = t.split(".")
    if len(parts) == 2:
        parts = [default_project] + parts
    if len(parts) != 3 or not all(parts):
        return None
    proj, ds, name = parts
    if "*" in name:
        name = name[: name.index("*")].rstrip("_") + "_*"
    elif re.search(r"_\d{8}$", name):  # 복구 잡 등이 날짜를 박아 쓴 샤드 → 그룹으로
        name = name[:-8] + "*"
    if "*" in ds or "*" in proj:
        return None
    return f"{proj}.{ds}.{name}"


def gcs_prefix_of(uri: str) -> tuple[str, str] | None:
    """gs://bucket/dir/*/*/*/file-*.log.gz → (bucket, 'dir'). 와일드카드·날짜 이전까지의 디렉터리."""
    m = re.match(r"gs://([^/]+)/?(.*)$", uri.strip().strip("'\""))
    if not m:
        return None
    bucket, rest = m.group(1), m.group(2)
    if "*" in bucket:
        return None
    segs = rest.split("/")
    keep: list[str] = []
    for i, s in enumerate(segs):
        last = i == len(segs) - 1
        if "*" in s or re.fullmatch(r"\d{4}|\d{2}|dt=.*|date=.*|year=.*", s) or (last and "." in s):
            break
        if last and not uri.rstrip().endswith("/"):
            break  # 마지막 조각은 파일 이름
        keep.append(s)
    return bucket, "/".join(x for x in keep if x)


# ─────────────────────────────────────────────────────────────────────────────
# 셸 해석 — 변수 펼치기 + gsutil cp / bq load 추출
# ─────────────────────────────────────────────────────────────────────────────
@dataclass
class ShellAction:
    kind: str           # "gcs_upload" | "bq_load"
    src: str            # 펼친 원본 경로 (로컬 또는 gs://)
    dst: str            # gs:// 경로 또는 BQ 테이블


_ASSIGN = re.compile(r"^\s*(?:export\s+|local\s+|readonly\s+)?([A-Za-z_][A-Za-z0-9_]*)=(.*)$")
_VAR = re.compile(r"\$\{([A-Za-z_][A-Za-z0-9_]*|\d+)(?:[:#%/][^}]*)?\}|\$([A-Za-z_][A-Za-z0-9_]*|\d)")


def _strip_cmd_subst(s: str) -> str:
    """$( ... ) / `...` 는 실행하지 않고 `*` 로 둔다 (주로 date 계산)."""
    out, i, depth = [], 0, 0
    while i < len(s):
        if s.startswith("$(", i):
            depth, j = 1, i + 2
            while j < len(s) and depth:
                depth += {"(": 1, ")": -1}.get(s[j], 0)
                j += 1
            out.append("*")
            i = j
            continue
        if s[i] == "`":
            j = s.find("`", i + 1)
            out.append("*")
            i = len(s) if j < 0 else j + 1
            continue
        out.append(s[i])
        i += 1
    return "".join(out)


def _expand(s: str, env: dict[str, str]) -> str:
    s = _strip_cmd_subst(s)
    for _ in range(5):  # 변수 안의 변수
        new = _VAR.sub(lambda m: env.get(m.group(1) or m.group(2), "*"), s)
        if new == s:
            break
        s = new
    return s


def _unquote_value(v: str) -> str:
    v = v.strip()
    v = re.sub(r"\s+#.*$", "", v) if not v.startswith(("'", '"')) else v
    try:
        parts = shlex.split(v, posix=True)
        return " ".join(parts)
    except ValueError:
        return v.strip("'\"")


def extract_shell_actions(script: str, args: Iterable[str] = ()) -> list[ShellAction]:
    """셸 텍스트에서 GCS 업로드·BQ 적재 명령을 뽑는다. 제어 흐름은 무시하고 위에서 아래로 읽는다."""
    env: dict[str, str] = {str(i + 1): a for i, a in enumerate(args)}
    actions: list[ShellAction] = []
    text = re.sub(r"\\\r?\n", " ", script)
    for raw in text.splitlines():
        line = raw.strip()
        if not line or line.startswith("#"):
            continue
        m = _ASSIGN.match(line)
        if m:
            name, val = m.group(1), m.group(2)
            if not val.lstrip().startswith("("):  # 배열 대입은 건너뜀
                env[name] = _expand(_unquote_value(val), env)
                continue
        expanded = _expand(line, env)
        for cmd in re.split(r"\s*(?:&&|\|\||;|\|)\s*", expanded):
            actions.extend(_actions_from_command(cmd))
    return actions


def _tokens(cmd: str) -> list[str]:
    try:
        return shlex.split(cmd, posix=True)
    except ValueError:
        return cmd.split()


def _actions_from_command(cmd: str) -> list[ShellAction]:
    toks = _tokens(cmd)
    if not toks:
        return []
    # sudo / env / time 같은 앞머리 제거
    while toks and toks[0] in ("sudo", "time", "nohup", "exec") or (toks and "=" in toks[0] and not toks[0].startswith("-")):
        toks = toks[1:]
    if not toks:
        return []
    prog = posixpath.basename(toks[0])
    if prog == "gsutil":
        args = [t for t in toks[1:]]
        # gsutil [-m] [-q] [-h H] cp [-r] src... dst
        while args and args[0].startswith("-"):
            flag = args.pop(0)
            if flag in ("-h", "-o") and args:
                args.pop(0)
        if not args or args[0] not in ("cp", "mv", "rsync"):
            return []
        rest = [a for a in args[1:] if not a.startswith("-")]
        if len(rest) >= 2 and rest[-1].startswith("gs://") and not rest[0].startswith("gs://"):
            return [ShellAction("gcs_upload", src, rest[-1]) for src in rest[:-1]]
        return []
    if prog == "bq" and len(toks) > 1:
        args = toks[1:]
        while args and args[0].startswith("-"):
            args.pop(0)
        if not args or args[0] != "load":
            return []
        pos = [a for a in args[1:] if not a.startswith("-")]
        if len(pos) >= 2:
            return [ShellAction("bq_load", pos[1], pos[0])]
    return []


# ─────────────────────────────────────────────────────────────────────────────
# Jenkins 잡
# ─────────────────────────────────────────────────────────────────────────────
@dataclass
class JenkinsJob:
    name: str
    disabled: bool
    remote_hosts: list[str]
    exec_commands: list[str]          # VM 에서 실행 (publish-over-ssh execCommand)
    shell_commands: list[str]         # Jenkins 에서 실행 (hudson.tasks.Shell)
    timer: list[str]
    upstream: list[str]
    downstream: list[str]


def parse_jenkins_job(name: str, xml_text: str) -> JenkinsJob | None:
    try:
        root = ET.fromstring(xml_text)
    except ET.ParseError:
        return None

    def texts(tag: str) -> list[str]:
        return [e.text for e in root.iter(tag) if e.text and e.text.strip()]

    def csv(tag: str) -> list[str]:
        return [x.strip() for t in texts(tag) for x in t.split(",") if x.strip()]

    return JenkinsJob(
        name=name,
        disabled=(root.findtext("disabled") or "false").strip().lower() == "true",
        remote_hosts=texts("configName"),
        exec_commands=texts("execCommand"),
        shell_commands=[e.text for e in root.iter("command") if e.text],
        timer=[s.strip() for s in texts("spec")],
        upstream=csv("upstreamProjects"),
        downstream=csv("childProjects"),
    )


_SCRIPT_CALL = re.compile(r"^(?:sudo\s+(?:-\S+\s+)*)?(?:sh|bash|/bin/bash|/bin/sh)?\s*(/\S+\.sh)\s*(.*)$")


# ─────────────────────────────────────────────────────────────────────────────
# 스냅샷 → 행
# ─────────────────────────────────────────────────────────────────────────────
@dataclass
class Snapshot:
    role: str                         # logstash | jenkins
    hostname: str
    manifest: dict
    files: dict[str, str]             # 아카이브 경로(/ 없이) → 텍스트


@dataclass
class Rows:
    assets: dict[str, dict] = field(default_factory=dict)
    edges: list[dict] = field(default_factory=list)
    issues: list[dict] = field(default_factory=list)
    stats: dict[str, int] = field(default_factory=dict)

    def bump(self, key: str, n: int = 1) -> None:
        self.stats[key] = self.stats.get(key, 0) + n

    def asset(self, asset_id: str, asset_type: str, account: str, namespace: str, name: str,
              meta: dict, url: str | None = None) -> None:
        cur = self.assets.get(asset_id)
        if cur:
            for k, v in meta.items():  # 같은 자산을 여러 근거가 언급하면 목록형 메타를 합친다
                if isinstance(v, list):
                    cur["metadata"][k] = sorted(set(cur["metadata"].get(k, [])) | set(v))
                else:
                    cur["metadata"].setdefault(k, v)
            return
        self.assets[asset_id] = {
            "asset_id": asset_id, "asset_type": asset_type, "display_name": name,
            "project_or_account": account, "namespace": namespace, "name": name,
            "url": url, "metadata": dict(meta),
        }

    def edge(self, src: str, dst: str, relation: str, statement_type: str, *,
             evidence_job_id: str, evidence_path: str, user_email: str | None = None,
             meta: dict | None = None) -> None:
        self.edges.append({
            "src_asset_id": src, "dst_asset_id": dst, "relation": relation,
            "statement_type": statement_type, "user_email": user_email,
            "evidence_job_id": evidence_job_id, "evidence_path": evidence_path,
            "metadata": meta or {},
        })

    def topic(self, cluster: str, topic: str, consumer: str) -> str:
        tid = topic_id(cluster, topic)
        env = "prd" if re.search(r"(^|_)prd(_|$)", topic) else ("stg" if re.search(r"(^|_)stg(_|$)", topic) else None)
        self.asset(tid, "kafka_topic", cluster, cluster, topic,
                   {"env": env, "consumers": [consumer], "discovered_by": "log_pipeline"})
        return tid

    def gcs(self, bucket: str, prefix: str, writer: str) -> str:
        gid = gcs_id(bucket, prefix)
        self.asset(gid, "gcs_path", bucket, prefix.split("/")[0] if prefix else "", prefix.strip("/") or bucket,
                   {"writers": [writer], "discovered_by": "log_pipeline"},
                   url=f"https://console.cloud.google.com/storage/browser/{bucket}/{prefix.strip('/')}")
        return gid

    def es(self, cluster: str, pattern: str, writer: str) -> str:
        eid = es_id(cluster, pattern)
        self.asset(eid, "es_index", cluster, cluster, pattern,
                   {"writers": [writer], "discovered_by": "log_pipeline"})
        return eid


@dataclass
class _FileOut:
    host: str
    directory: str
    topics: list[str]                 # topic asset ids
    pipeline: str
    conf_path: str
    conditional: bool


def _registered_pipelines(snap: Snapshot) -> list[tuple[str, list[str]]]:
    """manifest 의 등록 파이프라인 → [(pipeline_id, [아카이브 내 conf 경로])]."""
    out = []
    confs = [p for p in snap.files if p.startswith("etc/logstash/") and p.endswith(".conf")]
    for p in (snap.manifest.get("pipelines") or {}).get("registered", []):
        pc = p.get("path_config")
        if not pc:
            continue
        pat = pc.lstrip("/")
        matched = [c for c in confs if fnmatch.fnmatchcase(c, pat) or c.startswith(pat.rstrip("/") + "/")]
        out.append((p.get("id") or pc, matched))
    return out


def build_vm_rows(snaps: list[Snapshot], *, kafka_host_map: dict[str, str], loader_email: str | None,
                  rows: Rows | None = None) -> Rows:
    """Logstash·Jenkins 스냅샷 → 자산·엣지."""
    rows = rows or Rows()
    by_host = {s.hostname: s for s in snaps}
    file_outs: list[_FileOut] = []

    # ── Logstash ──────────────────────────────────────────────────────────
    for snap in (s for s in snaps if s.role == "logstash"):
        for pipeline_id, conf_paths in _registered_pipelines(snap):
            for conf_path in conf_paths:
                try:
                    plugins = parse_conf(snap.files[conf_path])
                except ParseError as e:
                    rows.issues.append({"kind": "logstash_parse_error", "host": snap.hostname,
                                        "path": "/" + conf_path, "detail": str(e)})
                    rows.bump("logstash_parse_error")
                    continue
                rows.bump("logstash_conf")
                consumer = f"logstash:{snap.hostname}/{pipeline_id}"
                topics: list[str] = []
                for p in plugins:
                    if p.section == "input" and p.name == "kafka":
                        cluster = kafka_cluster_of(p.settings.get("bootstrap_servers"), kafka_host_map)
                        tl = p.settings.get("topics") or []
                        tl = tl if isinstance(tl, list) else [tl]
                        topics += [rows.topic(cluster, t, consumer) for t in tl]
                        if p.settings.get("topics_pattern"):
                            rows.issues.append({"kind": "topics_pattern_unsupported", "host": snap.hostname,
                                                "path": "/" + conf_path, "detail": p.settings["topics_pattern"]})
                if not topics:
                    continue
                ev = dict(evidence_job_id=consumer, evidence_path=f"{snap.hostname}:/{conf_path}")
                for p in (p for p in plugins if p.section == "output"):
                    meta = {"conditional": True, "conditions": p.conditions} if p.conditions else {}
                    if p.name == "file" and p.settings.get("path"):
                        file_outs.append(_FileOut(snap.hostname, posixpath.dirname(wildcard_dates(str(p.settings["path"]))),
                                                  topics, pipeline_id, "/" + conf_path, bool(p.conditions)))
                    elif p.name == "google_bigquery":
                        s = p.settings
                        sep = s.get("table_separator", "_")
                        dst = bq_table_id(f"{s.get('project_id') or DEFAULT_BQ_PROJECT}.{s.get('dataset')}."
                                          f"{s.get('table_prefix')}{sep}*")
                        if dst:
                            for t in topics:
                                rows.edge(t, dst, "logstash", "BQ_STREAM", meta=meta, **ev)
                    elif p.name in ("elasticsearch", "opensearch"):
                        idx = wildcard_dates(str(p.settings.get("index") or "logstash-*"))
                        cluster = es_cluster_of(p.settings.get("hosts"))
                        for t in topics:
                            if "%{" in idx:  # 필드 참조 인덱스는 토픽별로 못 펼친다 → 패턴 그대로
                                rows.bump("es_index_field_ref")
                            rows.edge(t, rows.es(cluster, idx, consumer), "logstash", "ES_OUTPUT", meta=meta, **ev)

    # ── Jenkins ───────────────────────────────────────────────────────────
    uploads: list[tuple[str, str, str, str, str]] = []   # (host, local_src, gcs_id, job, evidence)
    loads_local: list[tuple[str, str, str, str]] = []     # (host, local_src, bq_id, job)
    loads_gcs: list[tuple[str, str, str]] = []            # (gcs_id, bq_id, job)
    for snap in (s for s in snaps if s.role == "jenkins"):
        for path, text in snap.files.items():
            m = re.match(r"var/lib/jenkins/jobs/(.+)/config\.xml$", path)
            if not m:
                continue
            name = m.group(1).replace("/jobs/", "/")
            job = parse_jenkins_job(name, text)
            if job is None:
                rows.bump("jenkins_xml_error")
                continue
            if job.disabled:
                rows.bump("jenkins_disabled")
                continue
            rows.bump("jenkins_active")
            jid = f"jenkins:{name}"
            acts: list[tuple[str | None, ShellAction]] = []
            for cmd in job.exec_commands:
                for host in job.remote_hosts or [None]:
                    sm = _SCRIPT_CALL.match(cmd.strip())
                    vm = by_host.get(host) if host else None
                    if sm and vm and sm.group(1).lstrip("/") in vm.files:
                        script = vm.files[sm.group(1).lstrip("/")]
                        acts += [(host, a) for a in extract_shell_actions(script, _tokens(sm.group(2)))]
                    else:
                        if sm and host:
                            rows.issues.append({"kind": "script_not_in_snapshot", "host": host,
                                                "path": sm.group(1), "detail": name})
                        acts += [(host, a) for a in extract_shell_actions(cmd)]
            for cmd in job.shell_commands:
                acts += [(None, a) for a in extract_shell_actions(cmd)]
            for host, a in acts:
                if a.kind == "gcs_upload":
                    g = gcs_prefix_of(a.dst)
                    if g and host:
                        uploads.append((host, a.src, rows.gcs(g[0], g[1], jid), jid, a.dst))
                elif a.kind == "bq_load":
                    dst = bq_table_id(a.dst)
                    if not dst:
                        continue
                    if a.src.startswith("gs://"):
                        g = gcs_prefix_of(a.src)
                        if g:
                            loads_gcs.append((rows.gcs(g[0], g[1], jid), dst, jid))
                    elif host:
                        loads_local.append((host, a.src, dst, jid))

    def owners(host: str, local: str) -> list[_FileOut]:
        return [f for f in file_outs if f.host == host and (local + "/").startswith(f.directory.rstrip("/") + "/")]

    gcs_of_file: dict[tuple[str, str], set[str]] = {}
    for host, src, gid, jid, _ in uploads:
        fos = owners(host, src)
        if not fos:
            rows.issues.append({"kind": "upload_without_logstash_file", "host": host, "path": src, "detail": jid})
            rows.bump("upload_unmatched")
            continue
        for fo in fos:
            gcs_of_file.setdefault((fo.host, fo.directory), set()).add(gid)
            meta = {"via_file": fo.directory, "logstash_pipeline": fo.pipeline}
            if fo.conditional:
                meta["conditional"] = True
            for t in fo.topics:
                rows.edge(t, gid, "logstash", "FILE_TO_GCS", evidence_job_id=jid,
                          evidence_path=f"{host}:{fo.conf_path}", meta=meta)
    for gid, dst, jid in loads_gcs:
        rows.edge(gid, dst, "log_load", "LOAD_FROM_GCS", evidence_job_id=jid, evidence_path=jid,
                  user_email=loader_email)
    for host, src, dst, jid in loads_local:
        fos = owners(host, src)
        if not fos:
            rows.issues.append({"kind": "load_without_logstash_file", "host": host, "path": src, "detail": jid})
            rows.bump("load_unmatched")
            continue
        for fo in fos:
            gids = gcs_of_file.get((fo.host, fo.directory))
            meta = {"via_file": fo.directory, "logstash_pipeline": fo.pipeline}
            if gids:  # 흐름 B — 같은 파일이 GCS 에도 보관된다
                for gid in gids:
                    rows.edge(gid, dst, "log_load", "LOAD_FROM_LOCAL", evidence_job_id=jid,
                              evidence_path=f"{host}:{fo.conf_path}", user_email=loader_email, meta=meta)
            else:
                for t in fo.topics:
                    rows.edge(t, dst, "log_load", "LOAD_FROM_LOCAL", evidence_job_id=jid,
                              evidence_path=f"{host}:{fo.conf_path}", user_email=loader_email, meta=meta)
    used = {(h, posixpath.dirname(s)) for h, s, *_ in uploads} | {(h, posixpath.dirname(s)) for h, s, *_ in loads_local}
    for fo in file_outs:
        if not any(h == fo.host and (d + "/").startswith(fo.directory.rstrip("/") + "/") for h, d in used):
            rows.issues.append({"kind": "logstash_file_not_shipped", "host": fo.host, "path": fo.directory,
                                "detail": fo.pipeline})
            rows.bump("file_not_shipped")
    return rows


# ─────────────────────────────────────────────────────────────────────────────
# Kafka Connect
# ─────────────────────────────────────────────────────────────────────────────
def _connect_bq_table(cfg: dict, topic: str) -> str | None:
    project = cfg.get("project") or DEFAULT_BQ_PROJECT
    dataset = cfg.get("defaultDataset")
    if not dataset and cfg.get("datasets"):  # 구버전: "regex=dataset"
        dataset = str(cfg["datasets"]).split("=")[-1]
    table = topic
    for pair in str(cfg.get("topic2TableMap") or "").split(","):
        if ":" in pair and pair.split(":")[0].strip() == topic:
            table = pair.split(":")[1].strip()
    for name in [t.strip() for t in str(cfg.get("transforms") or "").split(",") if t.strip()]:
        ttype = cfg.get(f"transforms.{name}.type", "")
        if ttype.endswith("DateShardedTopic"):     # 사내 SMT: {table.prefix}_YYYYMMDD
            table = f"{cfg.get(f'transforms.{name}.table.prefix') or table}_*"
        elif ttype.endswith("TimestampRouter"):
            fmt = cfg.get(f"transforms.{name}.topic.format", "${topic}-${timestamp}")
            table = wildcard_dates(fmt.replace("${topic}", table))
        elif ttype.endswith("RegexRouter"):
            try:
                table = re.sub(cfg.get(f"transforms.{name}.regex", "$^"),
                               cfg.get(f"transforms.{name}.replacement", "").replace("$", "\\"), table)
            except re.error:
                pass
    return bq_table_id(f"{project}.{dataset}.{table}") if dataset else None


def _connect_es_index(cfg: dict, topic: str) -> str:
    index = topic
    for name in [t.strip() for t in str(cfg.get("transforms") or "").split(",") if t.strip()]:
        ttype = cfg.get(f"transforms.{name}.type", "")
        if ttype.endswith("TimestampRouter"):
            index = wildcard_dates(cfg.get(f"transforms.{name}.topic.format", "${topic}-${timestamp}")
                                   .replace("${topic}", index))
    return index


def _connect_gcs(cfg: dict) -> tuple[str, str] | None:
    bucket = cfg.get("gcs.bucket.name")
    if not bucket:
        return None
    tmpl = cfg.get("file.name.template") or ""
    prefix = (cfg.get("file.name.prefix") or "") + tmpl.split("{{")[0]
    prefix = prefix.rsplit("/", 1)[0] if "/" in prefix else ""
    return bucket, prefix


def build_connect_rows(connectors: dict[str, dict], *, connect_cluster: str, kafka_cluster: str,
                       rows: Rows | None = None) -> Rows:
    """`/connectors?expand=info&expand=status` 응답 하나(Connect 클러스터 1개) → 자산·엣지."""
    rows = rows or Rows()
    for name, body in sorted(connectors.items()):
        cfg = (body.get("info") or {}).get("config") or {}
        state = ((body.get("status") or {}).get("connector") or {}).get("state")
        if (body.get("info") or {}).get("type") != "sink":
            continue
        rows.bump("connect_sink")
        cls = cfg.get("connector.class", "")
        topics = [t.strip() for t in str(cfg.get("topics") or "").split(",") if t.strip()]
        if cfg.get("topics.regex"):
            rows.issues.append({"kind": "topics_regex_unsupported", "host": connect_cluster, "path": name,
                                "detail": cfg["topics.regex"]})
        consumer = f"kafka_connect:{connect_cluster}/{name}"
        ev = dict(evidence_job_id=consumer, evidence_path=f"{connect_cluster}/connectors/{name}",
                  meta={"connector_class": cls, "state": state})
        for topic in topics:
            tid = rows.topic(kafka_cluster, topic, consumer)
            if cls.endswith("GcsSinkConnector"):
                g = _connect_gcs(cfg)
                if g:
                    rows.edge(tid, rows.gcs(g[0], g[1], consumer), "kafka_connect", "GCS_SINK", **ev)
            elif cls.endswith("BigQuerySinkConnector"):
                dst = _connect_bq_table(cfg, topic)
                if dst:
                    rows.edge(tid, dst, "kafka_connect", "BQ_SINK", **ev)
            elif cls.endswith(("OpensearchSinkConnector", "ElasticsearchSinkConnector")):
                cluster = es_cluster_of(str(cfg.get("connection.url") or "").split(",")[0])
                rows.edge(tid, rows.es(cluster, _connect_es_index(cfg, topic), consumer),
                          "kafka_connect", "ES_SINK", **ev)
            else:
                rows.bump("connect_unknown_class")
    return rows


# ─────────────────────────────────────────────────────────────────────────────
# 생산 컨테이너 / 서비스 귀속
# ─────────────────────────────────────────────────────────────────────────────
def attach_containers(rows: Rows, samples: dict[str, dict]) -> None:
    """토픽 메시지 샘플에서 얻은 생산 컨테이너를 붙인다 (container → topic, relation kafka_produce).

    samples: {topic asset_id: {"status": ok|empty|no_field|error, "containers": [container_name...]}}
      - Vector 가 파드 로그 경로에서 container_name 을 넣어 보내므로 레코드가 생산자를 직접 말해 준다.
        설정 파일에는 이 매핑이 없다(토픽은 앱이 로그 안의 `topic` 필드로 정한다).
      - status 는 토픽 메타에 남긴다. empty = 보존 기간 안에 메시지가 없음(쉬는 토픽 후보).
    """
    for tid, smp in samples.items():
        a = rows.assets.get(tid)
        if not a:
            continue
        a["metadata"]["sample_status"] = smp.get("status")
        for name in sorted(set(smp.get("containers") or [])):
            cid = container_id(name)
            env = "stg" if re.match(r"(stg|stage)-", name) else ("dev" if name.startswith("dev-") else "prd")
            rows.asset(cid, "app_container", "k8s", "k8s", name,
                       {"env": env, "topics": [a["name"]], "discovered_by": "log_pipeline"})
            a["metadata"].setdefault("producers", []).append(name)
            rows.edge(cid, tid, "kafka_produce", "LOG_RECORD", evidence_job_id="kafka_ui:message_sample",
                      evidence_path=a["name"])
            rows.bump("topic_container_edge")


def _topic_rule_service(tid: str, a: dict, prefix_rules: list[tuple[str, str]],
                        connect_services: dict[str, str], conf_dir_of: dict[str, str]) -> tuple[str | None, str | None]:
    """토픽 이름·소비 설정으로 정하는 서비스 (컨테이너를 모를 때의 폴백)."""
    for prefix, name in prefix_rules:
        if a["name"].startswith(prefix):
            return name, "PREFIX_RULE"
    for consumer in a["metadata"].get("consumers", []):
        m = re.match(r"kafka_connect:([^/]+)/", consumer)
        if m and m.group(1) in connect_services:
            return connect_services[m.group(1)], "CONNECT_CLUSTER"
    if tid in conf_dir_of:
        return conf_dir_of[tid], "CONF_DIR"
    return None, None


def attribute_services(rows: Rows, *, prefix_rules: list[tuple[str, str]],
                       connect_services: dict[str, str],
                       container_rules: list[tuple[str, str]] | None = None,
                       exclude_prefixes: list[str] | None = None) -> None:
    """서비스를 붙인다. 체인: service → container → topic, 컨테이너를 모르는 토픽은 service → topic.

    컨테이너의 서비스: ① container_rules(컨테이너 이름 접두사 → 서비스, 사람이 정한 매핑) — CONTAINER_RULE
                      ② 그 컨테이너가 쓰는 토픽의 규칙 기반 서비스 — TOPIC_FALLBACK
    토픽(컨테이너 없음)의 서비스: prefix_rules > 소비 Connect 클러스터 > Logstash conf 디렉터리
    exclude_prefixes 에 걸리는 토픽(인프라·운영 로그)은 서비스를 붙이지 않는다.
    근거는 엣지 statement_type 에 남는다.
    """
    container_rules = container_rules or []
    exclude_prefixes = exclude_prefixes or []
    conf_dir_of: dict[str, str] = {}
    for e in rows.edges:
        m = re.search(r":/etc/logstash/conf\.d/([^/]+)/", e["evidence_path"] or "")
        if m and e["src_asset_id"].startswith("kafka:"):
            conf_dir_of.setdefault(e["src_asset_id"], m.group(1))

    def add_service(svc: str) -> str:
        sid = service_id(svc)
        rows.asset(sid, "app_service", "service", "service", svc, {"discovered_by": "log_pipeline"})
        return sid

    topics = {tid: a for tid, a in rows.assets.items() if a["asset_type"] == "kafka_topic"}
    topic_svc = {tid: _topic_rule_service(tid, a, prefix_rules, connect_services, conf_dir_of)
                 for tid, a in topics.items()}

    # ── 컨테이너 → 서비스
    container_svc: dict[str, str] = {}
    for cid, c in [(k, v) for k, v in rows.assets.items() if v["asset_type"] == "app_container"]:
        svc, basis = None, None
        for prefix, name in container_rules:
            if c["name"].startswith(prefix):
                svc, basis = name, "CONTAINER_RULE"
                break
        if not svc:
            cands = [topic_svc[t][0] for t in topics
                     if c["name"] in topics[t]["metadata"].get("producers", []) and topic_svc[t][0]]
            if cands:
                svc, basis = max(set(cands), key=cands.count), "TOPIC_FALLBACK"
        if not svc:
            rows.bump("container_without_service")
            continue
        container_svc[c["name"]] = svc
        c["namespace"] = svc
        c["metadata"]["service"] = svc
        rows.edge(add_service(svc), cid, "service_owns", basis,
                  evidence_job_id=f"service_attribution:{basis.lower()}", evidence_path=c["name"])

    # ── 토픽: 생산 컨테이너가 있으면 그 서비스로 묶기만 하고(엣지는 컨테이너가 잇는다), 없으면 직접 잇는다
    for tid, a in topics.items():
        producers = a["metadata"].get("producers", [])
        if producers:
            svcs = [container_svc[p] for p in producers if p in container_svc]
            svc = max(set(svcs), key=svcs.count) if svcs else topic_svc[tid][0]
            if svc:
                a["metadata"]["service"] = svc
                a["namespace"] = svc  # MCP 개요 Kafka > 서비스 > 토픽 (자산 ID 에는 넣지 않는다)
            continue
        if any(a["name"].startswith(x) for x in exclude_prefixes):
            # 서비스 대상이 아닌 토픽(인프라·운영 로그) — conf 디렉터리 등 폴백도 붙이지 않는다.
            # namespace 를 Kafka 클러스터 이름으로 두면 MCP 개요에서 서비스처럼 보이므로 명시적으로 표시한다.
            a["metadata"]["service_excluded"] = True
            a["namespace"] = NAMESPACE_EXCLUDED
            rows.bump("topic_service_excluded")
            continue
        svc, basis = topic_svc[tid]
        if not svc:
            a["namespace"] = NAMESPACE_UNASSIGNED  # 어떤 규칙에도 안 걸림 — kafka_service_map.yml 보강 대상
            rows.bump("topic_without_service")
            continue
        a["metadata"]["service"] = svc
        a["namespace"] = svc
        rows.edge(add_service(svc), tid, "kafka_produce", basis,
                  evidence_job_id=f"service_attribution:{basis.lower()}", evidence_path=a["name"])
