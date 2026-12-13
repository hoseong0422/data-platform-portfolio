"""로그 파이프라인 리니지 수집 — VM 설정 스냅샷(GCS) + Kafka Connect REST → staging 3종.

로직은 parsers/log_pipeline.py(순수 함수)에 있고, 여기는 입출력만 한다.

※ 이 파일에는 스케줄러 이름과 "D·A·G" 를 함께 쓰지 않는다 — 두 단어가 모두 있으면 dag-processor 가
  safe mode 휴리스틱으로 이 파일을 DAG 후보로 import 하고, 단독 import 시 parsers 를 못 찾아
  "Broken DAG" import 오류가 난다(2026-11-02 실제 발생).
  - 입력 ①: gs://<bucket>/<prefix>/<role>/<host>/dt=YYYY-MM-DD/{manifest.json,configs.tar.gz}
            (discovery/vm_collector 가 VM cron 으로 매일 올린다)
  - 입력 ②: Kafka Connect 클러스터별 REST (수집 태스크와 같은 GKE 클러스터의 kafka-connect 네임스페이스)
  - 입력 ③: kafka-ui 메시지 API — 토픽별 최근 메시지에서 생산 컨테이너(container_name)만 읽는다
            (kafka-ui 는 Google OAuth 로 보호된다 — X-API-Key 헤더로 호출한다)
  - 출력:  catalog_staging_log_pipeline_{assets,edges,issues} 의 오늘(KST) 스냅샷 (DELETE → load job)
"""
from __future__ import annotations

import concurrent.futures
import io
import json
import logging
import re
import tarfile
import urllib.error
import urllib.parse
import urllib.request
from datetime import date, timedelta

import yaml
from google.cloud import bigquery, storage

from parsers.log_pipeline import (Rows, Snapshot, attach_containers, attribute_services,
                                  build_connect_rows, build_vm_rows)

log = logging.getLogger("discovery.log_pipeline")

STAGING_TABLES = {
    "assets": "catalog_staging_log_pipeline_assets",
    "edges": "catalog_staging_log_pipeline_edges",
    "issues": "catalog_staging_log_pipeline_issues",
}

# 오늘(KST) 스냅샷이 없으면 stale_snapshot issue 를 남기되, 이 기간 안의 마지막 스냅샷으로 리니지는
# 만든다 — VM cron 이 하루 빠졌다고 그날 리니지가 통째로 사라지면 안 된다. 이보다 오래된 호스트는
# 폐기된 서버로 보고 쓰지 않는다(자산은 finalize 의 last_seen 기준 정리로 사라진다).
MAX_SNAPSHOT_AGE_DAYS = 7


def load_vm_snapshots(bucket: str, prefix: str, today: date, rows: Rows) -> list[Snapshot]:
    """호스트별로 오늘 이전 가장 최근 스냅샷(manifest 가 있는 것만)을 읽는다."""
    client = storage.Client()
    latest: dict[tuple[str, str], str] = {}
    for blob in client.list_blobs(bucket, prefix=prefix.rstrip("/") + "/"):
        m = re.match(rf"{re.escape(prefix.rstrip('/'))}/([^/]+)/([^/]+)/dt=(\d{{4}}-\d{{2}}-\d{{2}})/manifest\.json$",
                     blob.name)
        if m and m.group(3) <= today.isoformat():
            key = (m.group(1), m.group(2))
            latest[key] = max(latest.get(key, ""), m.group(3))
    snaps: list[Snapshot] = []
    for (role, host), dt in sorted(latest.items()):
        base = f"{prefix.rstrip('/')}/{role}/{host}/dt={dt}"
        age = (today - date.fromisoformat(dt)).days
        if age > MAX_SNAPSHOT_AGE_DAYS:
            rows.issues.append({"kind": "expired_snapshot", "host": host, "path": base,
                                "detail": f"{age}일 전 스냅샷 — 사용하지 않음(서버 폐기 여부 확인)"})
            continue
        if age >= 1:
            rows.issues.append({"kind": "stale_snapshot", "host": host, "path": base,
                                "detail": f"{age}일 전 스냅샷 사용 — VM 수집 cron 확인 필요"})
        manifest = json.loads(client.bucket(bucket).blob(f"{base}/manifest.json").download_as_bytes())
        raw = client.bucket(bucket).blob(f"{base}/configs.tar.gz").download_as_bytes()
        files: dict[str, str] = {}
        with tarfile.open(fileobj=io.BytesIO(raw), mode="r:gz") as tar:
            for member in tar.getmembers():
                if member.isfile():
                    files[member.name] = tar.extractfile(member).read().decode("utf-8", "replace")
        rows.bump(f"snapshot_{role}")
        snaps.append(Snapshot(role, host, manifest, files))
    return snaps


def fetch_connectors(url: str, timeout: int = 15) -> dict:
    with urllib.request.urlopen(f"{url.rstrip('/')}/connectors?expand=info&expand=status",
                                timeout=timeout) as resp:
        return json.loads(resp.read().decode("utf-8"))


# 토픽당 읽는 최근 메시지 수 / 동시 요청 수. 생산 컨테이너를 알아내는 데는 몇 건이면 충분하다.
SAMPLE_MESSAGES_PER_TOPIC = 10
SAMPLE_WORKERS = 8

# kafka-ui API Key 헤더 (platform-repo kafka-ui/image/apikey-extension). 키는 로그·issues 에 남기지 않는다.
KAFKA_UI_API_KEY_HEADER = "X-API-Key"


class _NoRedirect(urllib.request.HTTPRedirectHandler):
    """리다이렉트를 따라가지 않는다.

    kafka-ui 는 인증이 없거나 틀리면 Google 로그인 페이지로 302 를 준다. urllib 기본 동작은 이를 따라가
    로그인 HTML 을 200 으로 받기 때문에, 모든 토픽이 조용히 'empty' 로 집계됐다(2026-11-18 OAuth 적용 때).
    따라가지 않으면 HTTPError(302)로 드러난다.
    """

    def redirect_request(self, req, fp, code, msg, headers, newurl):  # noqa: D102
        return None


_KAFKA_UI_OPENER = urllib.request.build_opener(_NoRedirect)


def _kafka_ui_get(url: str, api_key: str | None, timeout: int) -> str:
    headers = {KAFKA_UI_API_KEY_HEADER: api_key} if api_key else {}
    with _KAFKA_UI_OPENER.open(urllib.request.Request(url, headers=headers), timeout=timeout) as resp:
        return resp.read().decode("utf-8", "replace")


def check_kafka_ui(kafka_ui_url: str, api_key: str | None, timeout: int = 20) -> str | None:
    """샘플링 전에 kafka-ui 연결·인증을 확인한다. 정상이면 None, 아니면 원인(키 값은 넣지 않는다).

    토픽별 샘플은 실패해도 'error'/'empty' 로만 남아(평소에도 최근 메시지 없는 토픽이 많다) 인증 실패와
    구별되지 않는다. 그래서 한 번 미리 확인해 실패를 task 실패로 드러낸다.
    """
    try:
        _kafka_ui_get(f"{kafka_ui_url.rstrip('/')}/api/clusters", api_key, timeout)
        return None
    except urllib.error.HTTPError as e:
        if e.code in (301, 302, 303, 307, 308, 401):
            hint = "API Key 없음" if not api_key else "API Key 불일치"
            return f"HTTP {e.code} — 인증 실패({hint}). Connection kafka_ui_prd 와 kafka-ui Secret 의 키를 확인"
        return f"HTTP {e.code}"
    except Exception as e:  # noqa: BLE001
        return type(e).__name__


def _sample_topic(base: str, topic: str, timeout: int, api_key: str | None = None) -> dict:
    """토픽의 최근 메시지에서 container_name 만 꺼낸다.

    메시지 본문에는 광고 ID·IP 같은 개인 식별 정보가 들어 있다 — container_name 외에는 어떤 값도
    보관·로그하지 않는다.
    """
    url = (f"{base}/topics/{urllib.parse.quote(topic, safe='')}/messages/v2"
           f"?mode=LATEST&limit={SAMPLE_MESSAGES_PER_TOPIC}")
    try:
        raw = _kafka_ui_get(url, api_key, timeout)
    except Exception as e:  # noqa: BLE001
        return {"status": "error", "containers": [], "error": type(e).__name__}
    seen, containers = 0, set()
    for line in raw.splitlines():
        line = line.strip()
        if line.startswith("data:"):
            line = line[5:]
        try:
            ev = json.loads(line)
            msg = ev.get("message") if isinstance(ev, dict) else None
            value = (msg or {}).get("value") or (msg or {}).get("content")
            if not value:
                continue
            seen += 1
            rec = json.loads(value)
        except (ValueError, AttributeError, TypeError):
            continue
        name = rec.get("container_name") if isinstance(rec, dict) else None
        if isinstance(name, str) and name and name != "unknown":
            containers.add(name)
    status = "ok" if containers else ("no_field" if seen else "empty")
    return {"status": status, "containers": sorted(containers)}


def sample_topic_containers(kafka_ui_url: str, cluster: str, topic_ids: dict[str, str],
                            timeout: int = 20, api_key: str | None = None) -> dict[str, dict]:
    """{topic asset_id: topic 이름} → {topic asset_id: 샘플 결과}."""
    base = f"{kafka_ui_url.rstrip('/')}/api/clusters/{urllib.parse.quote(cluster, safe='')}"
    with concurrent.futures.ThreadPoolExecutor(SAMPLE_WORKERS) as ex:
        futures = {tid: ex.submit(_sample_topic, base, name, timeout, api_key) for tid, name in topic_ids.items()}
        return {tid: f.result() for tid, f in futures.items()}


def load_service_map(path: str) -> dict:
    with open(path, encoding="utf-8") as f:
        cfg = yaml.safe_load(f) or {}
    return {
        "prefix_rules": [(r["prefix"], r["service"]) for r in cfg.get("prefix_rules") or []],
        "connect_services": dict(cfg.get("connect_clusters") or {}),
        "container_rules": [(r["prefix"], r["service"]) for r in cfg.get("container_rules") or []],
        "exclude_prefixes": [str(x) for x in cfg.get("exclude_topics") or []],
    }


def build_rows(*, today: date, bucket: str, prefix: str, connect_urls: dict[str, str],
               kafka_host_map: dict[str, str], connect_kafka_cluster: str, loader_email: str | None,
               service_map_path: str, kafka_ui_url: str | None = None,
               kafka_ui_api_key: str | None = None) -> Rows:
    rows = Rows()
    snaps = load_vm_snapshots(bucket, prefix, today, rows)
    if not snaps:
        rows.issues.append({"kind": "no_vm_snapshot", "host": None, "path": f"gs://{bucket}/{prefix}",
                            "detail": "VM 설정 스냅샷이 하나도 없다"})
    build_vm_rows(snaps, kafka_host_map=kafka_host_map, loader_email=loader_email, rows=rows)
    for cluster, url in sorted(connect_urls.items()):
        try:
            build_connect_rows(fetch_connectors(url), connect_cluster=cluster,
                               kafka_cluster=connect_kafka_cluster, rows=rows)
        except Exception as e:  # noqa: BLE001 — 한 클러스터 장애가 나머지 수집을 막지 않게
            rows.issues.append({"kind": "connect_unreachable", "host": cluster, "path": url, "detail": str(e)[:500]})
            rows.bump("connect_unreachable")
    kafka_ui_problem = check_kafka_ui(kafka_ui_url, kafka_ui_api_key) if kafka_ui_url else None
    if kafka_ui_problem:
        # 샘플링을 건너뛰고 issue 로 남긴다. 호출한 task 가 staging 적재 뒤 실패시켜 retry 를 유도한다.
        rows.issues.append({"kind": "kafka_ui_unavailable", "host": "kafka-ui", "path": kafka_ui_url,
                            "detail": kafka_ui_problem})
        rows.bump("kafka_ui_unavailable")
    elif kafka_ui_url:
        # 클러스터별로 나눠 샘플링 (kafka-ui 는 클러스터 이름으로 조회한다)
        by_cluster: dict[str, dict[str, str]] = {}
        for tid, a in rows.assets.items():
            if a["asset_type"] == "kafka_topic":
                by_cluster.setdefault(a["project_or_account"], {})[tid] = a["name"]
        for cluster, topic_ids in sorted(by_cluster.items()):
            samples = sample_topic_containers(kafka_ui_url, cluster, topic_ids, api_key=kafka_ui_api_key)
            for tid, smp in samples.items():
                rows.bump(f"topic_sample_{smp['status']}")
                if smp["status"] == "error":
                    rows.issues.append({"kind": "topic_sample_error", "host": cluster,
                                        "path": topic_ids[tid], "detail": smp.get("error")})
            attach_containers(rows, samples)
    attribute_services(rows, **load_service_map(service_map_path))
    return rows


def _dedup_edges(edges: list[dict]) -> list[dict]:
    seen: dict[tuple, dict] = {}
    for e in edges:
        key = (e["src_asset_id"], e["dst_asset_id"], e["relation"], e["statement_type"], e["evidence_job_id"])
        seen.setdefault(key, e)
    return list(seen.values())


def load_to_staging(client: bigquery.Client, dataset: str, today: date, rows: Rows) -> dict[str, int]:
    """오늘 스냅샷을 지우고 load job 으로 다시 쓴다.

    insert_rows_json(스트리밍) 대신 load job 을 쓰는 이유: 스트리밍 버퍼에 남은 행은 약 30분간
    DELETE 할 수 없어, 같은 날 재실행(retry/수동 재실행)이 DELETE 단계에서 실패한다.
    """
    payload = {
        "assets": [{**a, "snapshot_date": today.isoformat()} for a in rows.assets.values()],
        "edges": [{**e, "snapshot_date": today.isoformat()} for e in _dedup_edges(rows.edges)],
        "issues": [{**i, "snapshot_date": today.isoformat()} for i in rows.issues],
    }
    counts = {}
    for key, table in STAGING_TABLES.items():
        fq = f"{dataset}.{table}"
        client.query(f"DELETE FROM `{fq}` WHERE snapshot_date = DATE('{today.isoformat()}')").result()
        data = payload[key]
        if data:
            job = client.load_table_from_json(
                data, fq,
                job_config=bigquery.LoadJobConfig(
                    write_disposition=bigquery.WriteDisposition.WRITE_APPEND,
                    schema=client.get_table(fq).schema,
                ),
            )
            job.result()
        counts[key] = len(data)
    return counts


def default_today() -> date:
    from datetime import datetime, timezone
    return (datetime.now(timezone.utc) + timedelta(hours=9)).date()
