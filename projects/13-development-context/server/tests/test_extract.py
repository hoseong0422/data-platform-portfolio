"""결정적 추출 규칙. 사례는 airflow-dags 최근 PR(pr-analysis-airflow-dags.md)에서 가져왔다."""

from __future__ import annotations

from contexthub.extract import FileChange, PullData, assets, revert_targets, work_item_keys


def pr(number=500, title="", body="", head_ref="main", files=()):
    return PullData(number, title, body, head_ref, list(files))


def test_work_item_spellings_observed_in_data_airflow():
    assert work_item_keys(pr(title="PROJ-1234 Z016 인증 전환"), ["PROJ"]) == [("PROJ-1234", "title")]
    assert work_item_keys(pr(title="Proj 1234 z006"), ["PROJ"]) == [("PROJ-1234", "title")]
    assert work_item_keys(pr(title="PROJ-1234-y004] Y004"), ["PROJ"]) == [("PROJ-1234", "title")]


def test_title_wins_over_branch_and_branch_only_is_marked():
    assert work_item_keys(pr(title="PROJ-1234 a", head_ref="PROJ-1234"), ["PROJ"]) == [("PROJ-1234", "title")]
    # #435: 제목엔 키가 없고 브랜치만 다른 작업 키 — 약한 연결로 남는다
    assert work_item_keys(pr(title="Y002 실패 알림 추가", head_ref="PROJ-1234"), ["PROJ"]) == [("PROJ-1234", "branch")]


def test_no_key_means_no_link():
    assert work_item_keys(pr(title="json_columns 필드 추가", head_ref="feat/embulk-json-columns"), ["PROJ"]) == []


def test_revert_link_needs_keyword_and_number_on_same_line():
    body = "과제 drop 으로 #405 의 JSON 적재를 되돌립니다.\n- SELECT 컬럼 명시(#405·#406)는 유지"
    assert revert_targets(pr(number=412, title="P001 원복", body=body)) == [405]


def test_recovery_word_without_number_is_not_linked():
    assert revert_targets(pr(number=409, title="Z001 복구")) == []
    assert revert_targets(pr(number=427, title="PROJ-1234 service-i 적재 롤백")) == []


def test_github_revert_template_and_future_numbers():
    assert revert_targets(pr(number=50, body='Reverts example-org/airflow-dags#41')) == [41]
    assert revert_targets(pr(number=50, title="revert #99")) == []


def test_assets_from_paths_body_and_added_lines():
    files = [
        FileChange("dags/prd/config/P001_service-c_x_daily.yml", "modified", patch="-x\n+ `my-project.service_d.offers` 적재"),
        FileChange("dags/prd/schemas/P101/complete_callback.json", "added"),
        FileChange("dags/prd/B001-1_service-a_daily.py", "modified"),
        FileChange("dags/prd/classes/task.py", "modified"),
    ]
    body = "`my-project.temp.bak_20261029` 백업"
    assert assets(pr(body=body, files=files)) == [
        ("bq_table", "my-project.service_d.offers"),
        ("bq_table", "my-project.temp.bak_20261029"),
        ("dag", "B001-1"),
        ("dag", "P001"),
        ("dag", "P101"),
    ]


def test_removed_lines_do_not_create_assets():
    f = FileChange("dags/x.py", "modified", patch="- `p-1234.d.t` 삭제")
    assert assets(pr(files=[f])) == []


def test_per_repo_rules_module_for_service_repos():
    files = [FileChange("contexthub/server/tests/test_extract.py", "added", patch="+ `my-project.service_d.offers`"),
             FileChange("contexthub/deploy/secrets.env.example", "added"),
             FileChange("CLAUDE.md", "modified"),
             FileChange("vector/alerts/x.json", "modified")]
    body = "`secrets.env.example` 를 복사한다. `project.dataset.table` 형식"
    assert assets(pr(body=body, files=files), ["module"]) == [("module", "contexthub"), ("module", "vector")]


def test_bq_rule_skips_tests_docs_and_file_names():
    files = [FileChange("tests/test_a.py", "added", patch="+ `my-project.d.fake`"),
             FileChange("README.md", "modified", patch="+ `doc-proj.d.example_table`"),
             FileChange("dags/prd/config/P001_a.yml", "modified", patch="+ `real-proj.service_d.offers`")]
    body = "`secrets.env.example` 참고, `real-proj.temp.bak_1` 백업"
    assert assets(pr(body=body, files=files)) == [
        ("bq_table", "real-proj.service_d.offers"), ("bq_table", "real-proj.temp.bak_1"), ("dag", "P001")]
