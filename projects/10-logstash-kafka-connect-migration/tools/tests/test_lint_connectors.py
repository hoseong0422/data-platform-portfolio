"""lint_connectors.py 단위 테스트. 표준 라이브러리만 쓴다.

    python3 -m unittest discover -s kafka-connect/tests -v      # 레포 루트에서

픽스처의 URL·project 는 플레이스홀더다(레포 문서 규칙). 토픽·prefix 는 실제 pilot 구조를 따랐다.
"""
import copy
import io
import json
import os
import sys
import unittest
from contextlib import redirect_stdout

sys.path.insert(0, os.path.join(os.path.dirname(os.path.abspath(__file__)), ".."))
import lint_connectors as L  # noqa: E402

ES = "io.aiven.kafka.connect.opensearch.OpensearchSinkConnector"
BQ = "com.wepay.kafka.connect.bigquery.BigQuerySinkConnector"
DST = "com.example.kafka.connect.smt.DateShardedTopic"


def es(topic, prefix, blocks=None, size=None, alias="shard", chain=("ts", "ver", "{a}")):
    """pilot 형태의 ES 커넥터. alias 로 DateShardedTopic 별칭을 바꾼다."""
    names = [c.format(a=alias) for c in chain]
    cfg = {
        "connector.class": ES,
        "topics": topic,
        "connection.url": "http://ES_HOST_1:9200",
        "errors.deadletterqueue.topic.name": None,
        "transforms": ",".join(names),
        "transforms.ts.type": "com.example.kafka.connect.smt.LogstashTimestamp$Value",
        "transforms.ver.type": "org.apache.kafka.connect.transforms.InsertField$Value",
        f"transforms.{alias}.type": DST,
        f"transforms.{alias}.table.prefix": prefix,
        f"transforms.{alias}.separator": "-",
        f"transforms.{alias}.date.format": "yyyyMMdd",
    }
    del cfg["errors.deadletterqueue.topic.name"]
    if blocks is not None:
        cfg[f"transforms.{alias}.partition.blocks"] = blocks
    if size is not None:
        cfg[f"transforms.{alias}.partition.block.size"] = size
    return cfg


def pilot():
    """pilot values 의 prd+stg 병합 구조 (use / cancel) + 단일 토픽 대상 하나."""
    b_use = "coupon_prd_use:1,coupon_stg_use:2"
    b_can = "coupon_prd_cancel:1,coupon_stg_cancel:2"
    return {
        "coupon_prd_use-es": es("coupon_prd_use", "test_coupon_use", b_use, "1000"),
        # 순서만 다른 같은 매핑, block.size 생략(= 기본값 1000)
        "coupon_stg_use-es": es("coupon_stg_use", "test_coupon_use",
                                   "coupon_stg_use:2, coupon_prd_use:1"),
        "coupon_prd_cancel-es": es("coupon_prd_cancel", "test_coupon_cancel", b_can, "1000"),
        "coupon_stg_cancel-es": es("coupon_stg_cancel", "test_coupon_cancel", b_can, "1000"),
        # 토픽 하나뿐인 대상 — blocks 없음
        "coupon_prd_batch_application-es": es("coupon_prd_batch_application",
                                                 "test_coupon_batch_application_log"),
        # 토픽 하나뿐인 대상 — blocks 있음(stg 짝 커넥터가 없다). 무해하므로 통과
        "service-c_event_prd_admin_application-es": es(
            "service-c_event_prd_admin_application", "test_service-c_event_admin_application_log",
            "service-c_event_prd_admin_application:1,service-c_event_stg_admin_application:2", "1000"),
    }


def run(conns):
    """main() 을 그대로 돌려 (rc, 출력) 을 돌려준다."""
    out = io.StringIO()
    stdin = sys.stdin
    sys.stdin = io.StringIO(json.dumps(conns))
    try:
        with redirect_stdout(out):
            rc = L.main()
    finally:
        sys.stdin = stdin
    return rc, out.getvalue()


class CrossConnectorBlocks(unittest.TestCase):
    def assertFails(self, conns, *names, contains=None):
        errs, _ = L.lint_cross(conns)
        self.assertEqual(set(errs), set(names), errs)
        if contains:
            for n in names:
                self.assertIn(contains, "\n".join(errs[n]))
        rc, out = run(conns)
        self.assertEqual(rc, 1)
        for n in names:
            self.assertIn(f"  FAIL  {n}", out)

    def test_pilot_prd_stg_passes(self):
        conns = pilot()
        self.assertEqual(L.lint_cross(conns), ({}, []))
        rc, out = run(conns)
        self.assertEqual(rc, 0, out)
        self.assertIn(f"정적 검사: {len(conns)}/{len(conns)} 통과", out)

    def test_blocks_mapping_differs(self):
        conns = pilot()
        conns["coupon_stg_use-es"] = es("coupon_stg_use", "test_coupon_use",
                                           "coupon_prd_use:1,coupon_stg_use:3")
        self.assertFails(conns, "coupon_prd_use-es", "coupon_stg_use-es",
                         contains="partition.blocks 가 커넥터마다 다르다")
        # 다른 대상(cancel)은 영향받지 않는다
        self.assertNotIn("coupon_prd_cancel-es", L.lint_cross(conns)[0])

    def test_block_size_differs(self):
        conns = pilot()
        conns["coupon_stg_cancel-es"]["transforms.shard.partition.block.size"] = "2000"
        self.assertFails(conns, "coupon_prd_cancel-es", "coupon_stg_cancel-es",
                         contains="partition.block.size 가 커넥터마다 다르다")

    def test_block_size_default_equals_explicit_1000(self):
        conns = pilot()
        del conns["coupon_prd_cancel-es"]["transforms.shard.partition.block.size"]
        self.assertEqual(L.lint_cross(conns)[0], {})

    def test_one_side_missing_blocks(self):
        conns = pilot()
        del conns["coupon_stg_cancel-es"]["transforms.shard.partition.blocks"]
        self.assertFails(conns, "coupon_prd_cancel-es", "coupon_stg_cancel-es",
                         contains="coupon_stg_cancel-es: transforms.shard.partition.blocks 가 없다")

    def test_merged_topic_not_in_blocks(self):
        conns = pilot()
        # 세 번째 토픽이 같은 index 로 합쳐지는데, 셋 다 blocks 에 그 토픽이 없다
        conns["coupon_dev_use-es"] = es("coupon_dev_use", "test_coupon_use",
                                           "coupon_prd_use:1,coupon_stg_use:2")
        self.assertFails(conns, "coupon_prd_use-es", "coupon_stg_use-es", "coupon_dev_use-es",
                         contains="합쳐지는 토픽 coupon_dev_use 이 없다")

    def test_multi_topic_single_connector_without_blocks(self):
        conns = {"reward_log-bq": {
            "connector.class": BQ, "topics": "reward_log,svc_prd_reward,reward_log_stg",
            "project": "PROJECT_ID", "defaultDataset": "DATASET",
            "transforms": "insertType,shard,fixschema",
            "transforms.shard.type": DST, "transforms.shard.table.prefix": "reward_log",
        }}
        self.assertFails(conns, "reward_log-bq", contains="partition.blocks 가 없다")
        conns["reward_log-bq"]["transforms.shard.partition.blocks"] = \
            "reward_log:0,svc_prd_reward:1,reward_log_stg:2"
        self.assertEqual(L.lint_cross(conns)[0], {})

    def test_non_shard_alias_recognized(self):
        conns = pilot()
        for n in ("coupon_prd_use-es", "coupon_stg_use-es"):
            topic = conns[n]["topics"]
            conns[n] = es(topic, "test_coupon_use", alias="route",
                          blocks="coupon_prd_use:1" if n.startswith("coupon_prd") else
                          "coupon_prd_use:1,coupon_stg_use:2")
        # 별칭이 shard 가 아니어도 type 으로 찾아 불일치를 잡는다
        self.assertFails(conns, "coupon_prd_use-es", "coupon_stg_use-es",
                         contains="partition.blocks 가 커넥터마다 다르다")
        conns["coupon_prd_use-es"]["transforms.route.partition.blocks"] = \
            "coupon_prd_use:1,coupon_stg_use:2"
        self.assertEqual(L.lint_cross(conns)[0], {})
        # 누락 메시지도 실제 별칭 이름으로 나온다
        del conns["coupon_stg_use-es"]["transforms.route.partition.blocks"]
        self.assertFails(conns, "coupon_prd_use-es", "coupon_stg_use-es",
                         contains="transforms.route.partition.blocks 가 없다")

    def test_alias_named_shard_but_other_type_is_ignored(self):
        cfg = es("t1", "x", "t1:0")
        cfg["transforms.shard.type"] = "org.apache.kafka.connect.transforms.InsertField$Value"
        self.assertIsNone(L.dst_of(cfg))

    def test_bq_different_dataset_is_different_target(self):
        base = {"connector.class": BQ, "project": "PROJECT_ID", "transforms": "shard",
                "transforms.shard.type": DST, "transforms.shard.table.prefix": "reward_log"}
        conns = {
            "svc_prd_reward-bq": dict(base, topics="svc_prd_reward", defaultDataset="DATASET_A"),
            "reward_log_stg-bq": dict(base, topics="reward_log_stg", defaultDataset="DATASET_B"),
        }
        self.assertEqual(L.lint_cross(conns)[0], {})
        conns["reward_log_stg-bq"]["defaultDataset"] = "DATASET_A"
        self.assertFails(conns, "svc_prd_reward-bq", "reward_log_stg-bq")

    def test_es_url_is_not_part_of_target(self):
        # 같은 클러스터를 다른 노드 URL 로 가리킬 수 있으므로 URL 이 달라도 같은 대상으로 본다
        conns = pilot()
        conns["coupon_stg_use-es"]["connection.url"] = "http://ES_HOST_2:9200"
        del conns["coupon_stg_use-es"]["transforms.shard.partition.blocks"]
        self.assertFails(conns, "coupon_prd_use-es", "coupon_stg_use-es")

    def test_same_topic_two_connectors_is_not_merge(self):
        # service-f -es-2/-es-3: 같은 토픽을 필터로 나눠 같은 index 에 쓴다 — 좌표가 같은 레코드라 충돌 아님
        tr = {"transforms": "TimestampRouter",
              "transforms.TimestampRouter.type": L.TS_ROUTER,
              "transforms.TimestampRouter.topic.format": "${topic}-${timestamp}",
              "transforms.TimestampRouter.timestamp.format": "yyyyMMdd"}
        conns = {f"svcf_dev_admin-es-{i}": dict(tr, **{"connector.class": ES, "topics": "svcf_dev_admin"})
                 for i in (2, 3)}
        self.assertEqual(L.lint_cross(conns), ({}, []))

    def test_timestamp_router_collides_with_shard_prefix(self):
        # 라우터만 쓰는 커넥터의 출력 이름이 다른 커넥터의 DateShardedTopic 출력과 같아지는 경우
        conns = {
            "foo-es": {"connector.class": ES, "topics": "foo", "transforms": "r",
                       "transforms.r.type": L.TS_ROUTER},
            "bar-es": es("bar", "foo", "bar:1,foo:0"),
        }
        self.assertEqual(L.output_name("foo", conns["foo-es"])[0], "foo-{yyyyMMdd}")
        self.assertFails(conns, "foo-es", "bar-es", contains="foo-es: DateShardedTopic 이 없다")

    def test_regex_router_rename(self):
        cfg = {"transforms": "r", "transforms.r.type": L.RE_ROUTER,
               "transforms.r.regex": "(.*)_(prd|stg)_(.*)", "transforms.r.replacement": "$1_$3"}
        self.assertEqual(L.output_name("svc_prd_use", cfg)[0], "svc_use")
        self.assertEqual(L.output_name("nomatch", cfg)[0], "nomatch")

    def test_empty_prefix_keeps_topics_apart(self):
        conns = {"a-es": {"connector.class": ES, "topics": "a,b", "transforms": "s",
                          "transforms.s.type": DST}}
        self.assertEqual(L.lint_cross(conns)[0], {})

    def test_topics_regex_warns(self):
        conns = {"a-es": {"connector.class": ES, "topics.regex": "a.*"}}
        errs, warns = L.lint_cross(conns)
        self.assertEqual(errs, {})
        self.assertEqual(len(warns), 1)


class BlocksFormat(unittest.TestCase):
    def test_parse(self):
        self.assertEqual(L.parse_blocks(" a:1 , b:2 ,"), ({"a": 1, "b": 2}, []))
        for raw, msg in [("a", "형식"), ("a:x", "정수"), ("a:-1", "0 이상"),
                         ("a:1,a:2", "중복"), ("a:1,b:1", "같은 블록 번호")]:
            self.assertIn(msg, " ".join(L.parse_blocks(raw)[1]), raw)

    def test_lint_reports_bad_blocks_and_size(self):
        errs = L.lint("a-es", es("a", "x", "a:1,b:1", "0"))
        self.assertTrue(any("같은 블록 번호" in e for e in errs), errs)
        self.assertTrue(any("1 이상" in e for e in errs), errs)


class ExistingRules(unittest.TestCase):
    """기존 커넥터 단위 규칙 회귀."""

    def ok(self, name, cfg):
        self.assertEqual(L.lint(name, cfg), [])

    def bad(self, name, cfg, msg):
        errs = L.lint(name, cfg)
        self.assertTrue(any(msg in e for e in errs), errs)

    def test_names(self):
        base = {"connector.class": ES}
        self.ok("svc_prd_reward-bq", dict(base, topics="svc_prd_reward"))
        self.ok("svc_prd_reward-bq-test", dict(base, topics="svc_prd_reward"))
        self.ok("svcf_dev_admin-es-2", dict(base, topics="svcf_dev_admin"))
        self.ok("service-a_prd_applog-es", dict(base, topics="service-a"))   # 치환표
        self.ok("reward_log-bq", dict(base, topics="reward_log,svc_prd_reward"))     # 다중 토픽
        self.bad("svc_prd_reward-bq-tst", dict(base, topics="svc_prd_reward"), "이름 형식")
        self.bad("svc_prd_reward_bq", dict(base, topics="svc_prd_reward"), "`_`")
        self.bad("other-es", dict(base, topics="reward_log,svc_prd_reward"), "이름 접두")

    def test_names_topic_with_hyphen(self):
        # 토픽에서 온 `-` 는 그대로 둔다. 도착지는 맨 뒤 -<es|gcs|bq>[-n|-test] 로만 정해진다
        base = {"connector.class": ES}
        self.ok("gateway-command-log-es", dict(base, topics="gateway-command-log"))
        self.ok("gateway-command-log-gcs", dict(base, topics="gateway-command-log"))
        self.ok("mission_logic_application-sandbox-es", dict(base, topics="mission_logic_application-sandbox"))
        self.ok("gke-datahub-fluentd-logs-es-2", dict(base, topics="gke-datahub-fluentd-logs"))   # 예외 ②
        self.ok("gateway-command-log-bq-test", dict(base, topics="gateway-command-log"))          # 예외 ④
        self.ok("a-test-es", dict(base, topics="a-test"))   # 토픽이 -test 로 끝나도 접미사와 헷갈리지 않는다
        self.ok("a-es-gcs", dict(base, topics="a-es"))      # 토픽이 -es 로 끝나도 도착지는 맨 뒤 gcs
        self.ok("app.v1-es", dict(base, topics="app.v1"))  # `.` 도 Kafka 토픽 문자
        self.ok("App.V1-es", dict(base, topics="App.V1"))  # 대문자
        self.ok("gateway-command-log-es", dict(base, topics="gateway-command-log,x"))  # 예외 ③ 다중 토픽
        # 정규식이 넓어진 만큼 접두 검사가 지킨다 — 토픽과 다르면 실패
        self.bad("gateway-command-es", dict(base, topics="gateway-command-log"), "이름 접두")
        self.bad("a-es-gcs", dict(base, topics="a"), "이름 접두")   # 토픽 a 의 gcs 는 a-gcs
        self.bad("gateway-command-log-es", dict(base, topics="gateway_command_log"), "이름 접두")
        # 토픽 문자셋 밖이거나 도착지가 없으면 여전히 형식 위반
        self.bad("gateway command-log-es", dict(base, topics="gateway command-log"), "이름 형식")
        self.bad("gateway-command-log", dict(base, topics="gateway-command-log"), "이름 형식")
        self.bad("gateway-command-log-es-", dict(base, topics="gateway-command-log"), "이름 형식")
        self.bad("-es", dict(base, topics="x"), "이름 형식")
        self.bad("foo/bar-es", dict(base, topics="foo/bar"), "이름 형식")
        # 첫 글자가 `.`·`-` 면 형식 위반 — `.` 시작 파일은 register Job 글롭이 건너뛴다
        self.bad(".foo-es", dict(base, topics=".foo"), "이름 형식")
        self.bad("..-es", dict(base, topics=".."), "이름 형식")
        self.bad("-a-es", dict(base, topics="-a"), "이름 형식")

    def test_dlq(self):
        base = {"connector.class": ES, "topics": "t"}
        self.ok("t-es", dict(base, **{"errors.deadletterqueue.topic.name": "dlq-t-es"}))
        self.bad("t-es", dict(base, **{"errors.deadletterqueue.topic.name": "dlq-t"}), "DLQ")

    def test_scalar_and_class(self):
        self.bad("t-es", {"connector.class": ES, "topics": "t", "x": {"a": 1}}, "스칼라")
        self.bad("t-es", {"topics": "t"}, "connector.class")

    def test_main_output_format(self):
        rc, out = run({"t-es": {"connector.class": ES, "topics": "t"},
                       "bad_name": {"connector.class": ES, "topics": "t"}})
        self.assertEqual(rc, 1)
        self.assertIn("  OK    t-es", out)
        self.assertIn("  FAIL  bad_name", out)
        self.assertIn("정적 검사: 1/2 통과", out)

    def test_main_does_not_mutate(self):
        conns = pilot()
        snap = copy.deepcopy(conns)
        run(conns)
        self.assertEqual(conns, snap)


if __name__ == "__main__":
    unittest.main()
