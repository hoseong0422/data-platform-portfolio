"""DLQ 헤더 파싱과 민감값 마스킹 테스트. 표준 라이브러리만 사용한다.

    python3 -m unittest discover -s tests -v      # 레포 루트에서

픽스처 값은 만든 값이다. URL 은 플레이스홀더다(레포 문서 규칙).
"""
import io
import json
import os
import shutil
import subprocess
import sys
import tempfile
import unittest
from contextlib import redirect_stdout

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, os.path.join(HERE, ".."))
import dlq_inspect as D  # noqa: E402


def headers(topic, partition, offset, connector, reason, action_id="test_x-20261122+1001+77"):
    msg = ("Encountered a version conflict when executing batch 1 of 3 records. Reporting this error to the errant record "
           f"reporter and will not index record. Rest status: BAD_REQUEST, Action id: {action_id}, Error message: "
           f"OpenSearchException[OpenSearch exception [type=mapper_parsing_exception, reason={reason}]]; nested: "
           "OpenSearchException[OpenSearch exception [type=illegal_argument_exception, reason=x]];")
    return "|#|".join([f"__connect.errors.topic:{topic}", f"__connect.errors.partition:{partition}",
                       f"__connect.errors.offset:{offset}", f"__connect.errors.connector.name:{connector}",
                       "__connect.errors.stage:TASK_PUT", f"__connect.errors.exception.message:{msg}",
                       "__connect.errors.exception.stacktrace:java.lang.Exception: ...\n\tat a.b(C.java:1)"])


def line(ts, off, hdrs, value):
    return f"CreateTime:{ts}|K|Offset:{off}|K|{hdrs}|K|null|K|{json.dumps(value, ensure_ascii=False)}\n"


REASON = ("failed to parse field [object.openAt] of type [date] in document with id 'test_x-20261122+1001+77'. "
          "Preview of field's value: '2025-12-2 비밀'")
VALUE = {"object": {"openAt": "2025-12-2 비밀"}, "a": [{"r": 1}, {"r": 0.5}], "token": "eyJhbGciOi"}


class InspectTest(unittest.TestCase):

    def rows(self, raw, field=None):
        return [D.inspect(r, field) for r in D.parse(raw)]

    def test_원래_좌표와_가린_값(self):
        r, = self.rows(line(1795330744216, 0, headers("t", 1, 77, "t-es", REASON), VALUE))
        self.assertEqual(("t", "1", "77", "t-es", "TASK_PUT"), (r["topic"], r["partition"], r["offset"], r["connector"], r["stage"]))
        self.assertEqual("test_x-20261122+1001+77", r["action_id"])
        self.assertEqual("object.openAt", r["field"])
        self.assertEqual('"9999-99-9 가가" (str, len 12)', r["value_masked"])
        # 사유의 값 미리보기를 가린다. 값 원문은 어디에도 나오지 않는다
        out = json.dumps(r, ensure_ascii=False)
        self.assertNotIn("2025-12-2", out)
        self.assertNotIn("비밀", out)
        self.assertNotIn("eyJ", out)

    def test_배열_속_필드(self):
        r, = self.rows(line(1, 0, headers("t", 0, 1, "t-es", "mapper [a.r] cannot be changed from type [float] to [long]"),
                            VALUE))
        self.assertEqual("a.r", r["field"])
        self.assertEqual("[9 (int), 9.9 (float)]", r["value_masked"])
        self.assertEqual("mapper [a.r] cannot be changed from type [float] to [long]", r["reason"])

    def test_헤더가_두_벌이면_첫_벌(self):
        h = headers("t", 2, 13, "t-es", REASON) + "|#|" + headers("dlq-t-es", 0, 18, "t-es-dlqreplay", REASON)
        r, = self.rows(line(1, 5, h, VALUE))
        self.assertEqual(("t", "2", "13", "t-es", 2), (r["topic"], r["partition"], r["offset"], r["connector"], r["header_sets"]))

    def test_요약은_원본_좌표_중복을_센다(self):
        raw = "".join(line(1795330744216 + i, i, headers("t", 1, 77 if i < 3 else 78, "t-es", REASON), VALUE)
                      for i in range(4))
        buf = io.StringIO()
        with redirect_stdout(buf):
            D.summary(self.rows(raw))
        s, = [json.loads(x) for x in buf.getvalue().splitlines()]
        self.assertEqual((4, 2, 3), (s["records"], s["unique_originals"], s["max_copies"]))
        self.assertEqual([0, 3], s["dlq_offset"])
        self.assertNotIn("document with id", s["reason"])


