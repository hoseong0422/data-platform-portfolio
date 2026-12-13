"""FastMCP 인스턴스 정의 모듈.

`from dashboards.server import mcp` 로 import 하면 어떤 entry 에서 호출되든
sys.modules 의 단일 인스턴스가 공유된다 (app.py 가 __main__ 으로 로드돼도 안전).
"""
from __future__ import annotations

from fastmcp import FastMCP

mcp = FastMCP(
    "Discovery Agent",
    instructions=(
        "데이터 자산(MySQL / BigQuery / Looker + 로그 파이프라인 Kafka 토픽 / GCS / Elasticsearch) Discovery + Lineage 서버. "
        "사용자가 자산 관련 첫 요청을 하면, 임의로 추측하지 말고 discovery_overview 를 "
        "인자 없이 한 번 호출한다. 이 도구는 인터랙티브 드릴다운 앱이라, 사용자가 앱 안에서 "
        "소스(MySQL/BigQuery/Looker/Kafka/GCS/ES)를 클릭하면 컨테이너가, 컨테이너를 클릭하면 테이블 목록이 "
        "바로 로드된다(클릭은 CallTool 로 discovery_list_containers / discovery_list_tables 를 호출). "
        "따라서 모델이 매 단계 다시 호출할 필요 없이 '앱에서 소스를 클릭해 탐색하세요'라고 안내하면 된다. "
        "사용자가 앱에서 특정 테이블(자산)을 선택하면 '`<asset_id>` 자산을 선택했어요...' 라는 메시지가 "
        "채팅으로 전달된다. 이때는 다음 형식으로 응답한다: 먼저 '<asset_id>을 선택했습니다. 추가로 어떤 "
        "정보가 궁금하세요?' 라고 한 뒤, 아래 옵션을 불릿으로 제시하고 '어떤 걸 볼까요?' 로 마무리한다. "
        "옵션과 매핑 도구: (1) 리니지 — 해당 테이블의 데이터 흐름 그래프(discovery_lineage), "
        "(2) 비용/staleness — 스캔 비용 상위 자산·오래 갱신 안 된 자산(discovery_cost_top / discovery_staleness), "
        "(3) 최근 변경 자산 이력(discovery_recent_changes), "
        "(4) 적재 정보 — MySQL→BigQuery 적재 쿼리·주기·최근 적재 시각(discovery_ingestion_info; "
        "적재 시각은 KST 기준으로 반환되므로 그대로 KST 로 안내한다). "
        "사용자가 고르면 그 도구를 해당 asset_id(또는 table)로 호출한다. "
        "그 외 특정 자산 작업은 discovery_search / discovery_get_asset / discovery_lineage 등으로 진행하고, "
        "MySQL→BigQuery 적재 시간·쿼리 등 적재(embulk) 관련 문의는 별도 처리한다. "
        "로그 파이프라인 리니지는 서비스(service:) → 로그를 만든 컨테이너(container:) → Kafka 토픽(kafka:) → GCS 경로(gcs:) → BigQuery 테이블 순으로 "
        "이어지고, 토픽에서 BigQuery·ES 인덱스(es:)로 바로 가는 엣지도 있다. 어떤 로그가 어디로 적재되는지 묻으면 "
        "토픽이나 BQ 테이블 asset_id 로 discovery_lineage 를 호출한다."
    ),
)
