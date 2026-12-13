"""2단계(Docs·Slides 읽기 + 서비스별 감사 service) 단위 테스트."""

import asyncio
import json
import logging
import unittest
from unittest.mock import patch

from googleapiclient.errors import HttpError
from httplib2 import Response

import access_policy
import docs_slides_client
import drive_files
from access_policy import DOCUMENT_MIME, PRESENTATION_MIME, SPREADSHEET_MIME


def http_error(status: int) -> HttpError:
    return HttpError(Response({"status": status}), b'{"error": {"message": "x", "errors": [{"reason": "r"}]}}')


class FakeDrive:
    """files().get/list/export(...).execute() 흉내. export 는 형식별 응답(bytes 또는 HttpError)."""

    def __init__(self, meta=None, list_pages=None, exports=None, list_errors=None):
        self.meta = meta or {}
        self.list_pages = list(list_pages or [])
        self.exports = exports or {}
        self.list_errors = list_errors or {}
        self.calls = []
        self._next = None

    def files(self):
        return self

    def get(self, **kw):
        self.calls.append(("get", kw))
        self._next = lambda: self.meta
        return self

    def list(self, **kw):
        self.calls.append(("list", kw))
        err = self.list_errors.get(kw.get("driveId"))
        page = None if err else (self.list_pages.pop(0) if self.list_pages else {"files": []})

        def _ex():
            if err:
                raise err
            return page
        self._next = _ex
        return self

    def export(self, **kw):
        self.calls.append(("export", kw))
        res = self.exports.get(kw["mimeType"])

        def _ex():
            if isinstance(res, Exception):
                raise res
            return res
        self._next = _ex
        return self

    def execute(self):
        return self._next()


class ListFilesTest(unittest.TestCase):
    def setUp(self):
        access_policy.begin_capture()

    def test_unrestricted_uses_user_corpus(self):
        drive = FakeDrive(list_pages=[{"files": [{"id": "a"}]}])
        with patch.object(drive_files, "get_drive_policy", return_value=(frozenset(), frozenset())):
            out = drive_files.list_files_sync(drive, DOCUMENT_MIME, op="docs_list", fields_inner="id")
        self.assertEqual(out, [{"id": "a"}])
        kw = drive.calls[0][1]
        self.assertNotIn("driveId", kw)
        self.assertEqual(kw["q"], f"mimeType='{DOCUMENT_MIME}' and trashed=false")

    def test_allowed_drives_skip_blocked_and_inaccessible(self):
        drive = FakeDrive(
            list_pages=[{"files": [{"id": "a", "modifiedTime": "2026-01-01"}]}],
            list_errors={"d-forbidden": http_error(403)},
        )
        policy = (frozenset({"d1", "d-forbidden", "d-blocked"}), frozenset({"d-blocked"}))
        with patch.object(drive_files, "get_drive_policy", return_value=policy), \
             patch.object(access_policy, "get_active_grant", return_value=None):
            out = drive_files.list_files_sync(drive, PRESENTATION_MIME, op="slides_list", fields_inner="id")
        queried = {c[1]["driveId"] for c in drive.calls}
        self.assertEqual(queried, {"d1", "d-forbidden"})  # 차단 드라이브는 조회하지 않음
        self.assertEqual([f["id"] for f in out], ["a"])  # 멤버가 아닌 드라이브(403)는 건너뜀

    def test_other_errors_propagate(self):
        drive = FakeDrive(list_errors={"d1": http_error(500)})
        with patch.object(drive_files, "get_drive_policy", return_value=(frozenset({"d1"}), frozenset())):
            with self.assertRaises(HttpError):
                drive_files.list_files_sync(drive, DOCUMENT_MIME, op="docs_list", fields_inner="id")

    def test_exception_files_merged_and_truncated(self):
        drive = FakeDrive(list_pages=[{"files": [{"id": "a", "modifiedTime": "2026-01-01"}]}])
        extra = [{"id": "a"}, {"id": "x", "modifiedTime": "2026-03-01"}]
        with patch.object(drive_files, "get_drive_policy", return_value=(frozenset({"d1"}), frozenset())), \
             patch.object(access_policy, "get_active_grant", return_value=object()), \
             patch.object(access_policy, "list_named_share_files", return_value=extra) as named:
            out = drive_files.list_files_sync(drive, DOCUMENT_MIME, op="docs_list", fields_inner="id", page_size=1)
        self.assertEqual([f["id"] for f in out], ["x"])  # 수정 시각 역순 상위 1개
        self.assertEqual(access_policy.captured()["exception_result_count"], 1)  # 중복 a 제외
        self.assertIn(f"mimeType='{DOCUMENT_MIME}'", named.call_args.kwargs["base_q"])

    def test_content_search_uses_fulltext_without_ordering(self):
        drive = FakeDrive(list_pages=[{"files": [{"id": "b", "modifiedTime": "2026-01-01"}]},
                                      ])
        extra = [{"id": "x", "modifiedTime": "2026-12-01"}]
        with patch.object(drive_files, "get_drive_policy", return_value=(frozenset({"d1"}), frozenset())), \
             patch.object(access_policy, "get_active_grant", return_value=object()), \
             patch.object(access_policy, "list_named_share_files", return_value=extra) as named:
            out = drive_files.list_files_sync(
                drive, DOCUMENT_MIME, op="docs_search", fields_inner="id", name="매출", content=True, truncate=False,
            )
        kw = drive.calls[0][1]
        self.assertIn("fullText contains '매출'", kw["q"])
        self.assertNotIn("name contains", kw["q"])
        self.assertNotIn("orderBy", kw)  # 본문 검색은 정렬 없이 관련도 순
        self.assertIsNone(named.call_args.kwargs["order_by"])
        self.assertEqual([f["id"] for f in out], ["b", "x"])  # 수정 시각으로 재정렬하지 않음

    def test_content_search_unrestricted_has_no_order(self):
        drive = FakeDrive(list_pages=[{"files": []}])
        with patch.object(drive_files, "get_drive_policy", return_value=(frozenset(), frozenset())):
            drive_files.list_files_sync(drive, SPREADSHEET_MIME, op="search_spreadsheets", fields_inner="id",
                                        name="x", content=True)
        self.assertNotIn("orderBy", drive.calls[0][1])

    def test_title_search_keeps_ordering(self):
        drive = FakeDrive(list_pages=[{"files": []}])
        with patch.object(drive_files, "get_drive_policy", return_value=(frozenset(), frozenset())):
            drive_files.list_files_sync(drive, DOCUMENT_MIME, op="docs_search", fields_inner="id", name="x")
        self.assertEqual(drive.calls[0][1]["orderBy"], "modifiedTime desc")

    def test_query_name_escaping(self):
        q = drive_files.build_query(DOCUMENT_MIME, "O'Brien\\x", exact=True)
        self.assertTrue(q.endswith("and name='O\\'Brien\\\\x'"))
        self.assertIn("name contains 'a'", drive_files.build_query(DOCUMENT_MIME, "a"))
        self.assertTrue(drive_files.build_query(DOCUMENT_MIME, "O'B", exact=True, content=True)
                        .endswith("and fullText contains 'O\\'B'"))


class ReadTextTest(unittest.TestCase):
    def run_read(self, drive, kind="docs", max_chars=100, authorize=None):
        with patch.object(docs_slides_client, "build", return_value=drive), \
             patch.object(access_policy, "authorize_file", side_effect=authorize) as auth:
            res = asyncio.run(docs_slides_client.DocsSlidesClient.read_text(object(), kind, "f1", max_chars))
        return res, auth

    def doc_meta(self, mime=DOCUMENT_MIME):
        return {"id": "f1", "name": "회의록", "mimeType": mime, "modifiedTime": "t", "webViewLink": "u"}

    def test_docs_markdown(self):
        drive = FakeDrive(meta=self.doc_meta(), exports={"text/markdown": "# 제목\n본문".encode()})
        res, auth = self.run_read(drive)
        self.assertEqual(res["format"], "markdown")
        self.assertEqual(res["content"], "# 제목\n본문")
        self.assertEqual(res["document_id"], "f1")
        self.assertFalse(res["truncated"])
        kw = auth.call_args.kwargs
        self.assertEqual((kw["action"], kw["expected_mime"]), ("read", DOCUMENT_MIME))

    def test_inline_images_stripped_before_counting(self):
        md = "본문\n![][image1]\n\n[image1]: <data:image/png;base64,iVBORw0KGgo" + "A" * 5000 + "==>\n끝"
        drive = FakeDrive(meta=self.doc_meta(), exports={"text/markdown": md.encode()})
        res, _ = self.run_read(drive, max_chars=1000)
        self.assertEqual(res["images_omitted"], 1)
        self.assertIn("[image1]: <(이미지 생략)>", res["content"])
        self.assertFalse(res["truncated"])
        self.assertLess(res["total_chars"], 100)

    def test_docs_falls_back_to_plain_text(self):
        drive = FakeDrive(meta=self.doc_meta(), exports={"text/markdown": http_error(400), "text/plain": b"plain"})
        res, _ = self.run_read(drive)
        self.assertEqual((res["format"], res["content"]), ("text", "plain"))

    def test_slides_plain_text_and_truncation(self):
        drive = FakeDrive(meta=self.doc_meta(PRESENTATION_MIME), exports={"text/plain": b"abcdef"})
        res, _ = self.run_read(drive, kind="slides", max_chars=3)
        self.assertEqual(res["presentation_id"], "f1")
        self.assertEqual((res["content"], res["total_chars"], res["truncated"]), ("abc", 6, True))

    def test_wrong_type_is_error_not_exported(self):
        drive = FakeDrive(meta=self.doc_meta(SPREADSHEET_MIME))
        res, _ = self.run_read(drive)
        self.assertEqual(res["_status"], "error")
        self.assertFalse(any(c[0] == "export" for c in drive.calls))

    def test_policy_denial(self):
        drive = FakeDrive(meta=self.doc_meta())
        res, _ = self.run_read(drive, authorize=access_policy.DriveAccessDenied("no", "not_in_allowlist"))
        self.assertEqual(res, {"error": "no", "_status": "denied"})
        self.assertEqual(drive.calls, [])  # 거부되면 메타데이터·본문 조회 없음


class ServerAuditServiceTest(unittest.TestCase):
    def test_every_tool_has_action_and_service(self):
        import server
        tools = [t.name for t in server.mcp._tool_manager.list_tools()]
        self.assertEqual(sorted(tools), sorted(server.TOOL_ACTION))
        for t in tools:
            expected = ("google-docs-mcp" if t.startswith("docs_")
                        else "google-slides-mcp" if t.startswith("slides_") else "google-sheets-mcp")
            self.assertEqual(server._tool_service(t), expected)
            if t.startswith(("docs_", "slides_")):
                self.assertEqual(server.TOOL_ACTION[t], "read")

    def test_audit_records_carry_service(self):
        import server
        with self.assertLogs("server", level="INFO") as logs, \
             patch.object(server.audit_publisher, "publish"):
            server._audit("docs_read", "user.name@example.com", document_id="f1")
            server._audit_result("docs_read", "user.name@example.com", {"content": ""}, document_id="f1")
            server._audit("read_sheet", "user.name@example.com", spreadsheet_id="s1")
        services = [json.loads(m.split(":", 2)[2])["service"] for m in logs.output]
        self.assertEqual(services, ["google-docs-mcp", "google-docs-mcp", "google-sheets-mcp"])


if __name__ == "__main__":
    logging.disable(logging.NOTSET)
    unittest.main()
