"""access_policy 판정 단위 테스트.

Drive API 는 FakeDrive 로 대체한다. 실제 Google 동작(검색 조건이 이름 지정 공유에만 매칭되는지)은
test/probe_named_share.py 로 별도 실측한다.
"""

import json
import os
import tempfile
import unittest
from datetime import date
from unittest.mock import patch

import access_policy
from access_policy import DriveAccessDenied, SPREADSHEET_MIME

CEO = "user.name@example.com"
OTHER = "someone@example.com"
FILE_ID = "file-1"


class FakeDrive:
    """files().get(...).execute() / files().list(...).execute() 체인 흉내."""

    def __init__(self, meta=None, list_pages=None):
        self.meta = meta or {}
        self.list_pages = list_pages if list_pages is not None else [{"files": []}]
        self.get_calls = []
        self.list_calls = []
        self._op = None

    def files(self):
        return self

    def get(self, **kw):
        self.get_calls.append(kw)
        self._op = "get"
        return self

    def list(self, **kw):
        self.list_calls.append(kw)
        self._op = "list"
        return self

    def execute(self):
        if self._op == "get":
            return self.meta
        idx = len(self.list_calls) - 1
        return self.list_pages[idx] if idx < len(self.list_pages) else {"files": []}


def my_drive_meta(**over):
    meta = {
        "id": FILE_ID,
        "name": "테스트 시트",
        "mimeType": SPREADSHEET_MIME,
        "ownedByMe": False,
        "owners": [{"emailAddress": "colleague@example.com"}],
    }
    meta.update(over)
    return meta


class PolicyFileMixin:
    def setUp(self):
        access_policy._cache.update(ts=0.0, raw=None, policy=access_policy.EMPTY_POLICY)
        access_policy._warned.clear()
        self.tmp = tempfile.NamedTemporaryFile("w", suffix=".json", delete=False, encoding="utf-8")
        self.tmp.close()
        self.write_policy({
            "owner_domains": ["example.com"],
            "users": [{"email": CEO, "expires_at": "2027-05-31", "approval_ref": "ISMS-EXC-1"}],
        })
        self.patches = [
            patch.object(access_policy.settings, "drive_exception_policy_file", self.tmp.name),
            patch.object(access_policy, "_today_kst", return_value=date(2026, 11, 4)),
            patch.object(access_policy, "get_drive_policy", return_value=(frozenset({"allowed-drive"}), frozenset({"blocked-drive"}))),
        ]
        for p in self.patches:
            p.start()
        access_policy.begin_capture()

    def tearDown(self):
        for p in self.patches:
            p.stop()
        os.unlink(self.tmp.name)

    def write_policy(self, data):
        with open(self.tmp.name, "w", encoding="utf-8") as f:
            f.write(data if isinstance(data, str) else json.dumps(data))
        access_policy._cache.update(ts=0.0)

    def authorize(self, drive, *, email=CEO, action="read", drive_id=None):
        return access_policy.authorize_file(
            drive, FILE_ID, action=action, email=email, get_drive_id=lambda d, f: drive_id,
        )

    def assertDenied(self, code, fn):
        with self.assertRaises(DriveAccessDenied) as ctx:
            fn()
        self.assertEqual(ctx.exception.reason_code, code)
        self.assertEqual(access_policy.captured().get("reason_code"), code)


class SharedDrivePathTest(PolicyFileMixin, unittest.TestCase):
    def test_unrestricted_when_no_policy(self):
        with patch.object(access_policy, "get_drive_policy", return_value=(frozenset(), frozenset())):
            self.authorize(FakeDrive(), email=OTHER, action="update")
        self.assertEqual(access_policy.captured()["policy_path"], "unrestricted")

    def test_allowed_shared_drive(self):
        self.authorize(FakeDrive(), email=OTHER, action="update", drive_id="allowed-drive")
        self.assertEqual(access_policy.captured(), {"policy_path": "shared_drive_allowlist", "drive_id": "allowed-drive"})

    def test_blocked_shared_drive(self):
        self.assertDenied("blocked", lambda: self.authorize(FakeDrive(), drive_id="blocked-drive"))

    def test_exception_user_still_bound_by_allowlist_on_shared_drive(self):
        self.assertDenied("not_in_allowlist", lambda: self.authorize(FakeDrive(), drive_id="other-drive"))

    def test_blocklist_only_keeps_legacy_my_drive_behavior(self):
        with patch.object(access_policy, "get_drive_policy", return_value=(frozenset(), frozenset({"blocked-drive"}))):
            self.authorize(FakeDrive(), email=OTHER)
        self.assertEqual(access_policy.captured()["policy_path"], "blocklist_only")


class ExceptionPathTest(PolicyFileMixin, unittest.TestCase):
    def test_non_exception_user_denied_outside_shared_drive(self):
        drive = FakeDrive(my_drive_meta())
        self.assertDenied("not_in_allowlist", lambda: self.authorize(drive, email=OTHER))
        self.assertEqual(drive.get_calls, [])  # 예외 대상이 아니면 추가 API 호출 없음

    def test_missing_email_denied(self):
        self.assertDenied("not_in_allowlist", lambda: self.authorize(FakeDrive(my_drive_meta()), email=None))

    def test_email_match_is_case_insensitive(self):
        drive = FakeDrive(my_drive_meta(ownedByMe=True))
        self.authorize(drive, email=CEO.upper())
        self.assertEqual(access_policy.captured()["exception_basis"], "owner")

    def test_write_denied(self):
        drive = FakeDrive(my_drive_meta(ownedByMe=True))
        self.assertDenied("exception_write_not_allowed", lambda: self.authorize(drive, action="update"))
        self.assertEqual(drive.get_calls, [])

    def test_shortcut_or_other_type_denied(self):
        drive = FakeDrive(my_drive_meta(mimeType="application/vnd.google-apps.shortcut"))
        self.assertDenied("exception_unsupported_type", lambda: self.authorize(drive))

    def test_external_owner_denied(self):
        drive = FakeDrive(my_drive_meta(owners=[{"emailAddress": "partner@external.example"}]))
        self.assertDenied("exception_external_owner", lambda: self.authorize(drive))

    def test_missing_owner_denied(self):
        drive = FakeDrive(my_drive_meta(owners=[]))
        self.assertDenied("exception_external_owner", lambda: self.authorize(drive))

    def test_owned_by_me_allowed_without_search(self):
        drive = FakeDrive(my_drive_meta(ownedByMe=True, owners=[{"emailAddress": CEO}]))
        self.authorize(drive)
        self.assertEqual(drive.list_calls, [])
        self.assertEqual(access_policy.captured(), {
            "policy_path": "user_exception", "exception_basis": "owner", "approval_ref": "ISMS-EXC-1",
        })

    def test_named_share_allowed(self):
        drive = FakeDrive(my_drive_meta(), list_pages=[{"files": [{"id": "x"}, {"id": FILE_ID}]}])
        self.authorize(drive)
        self.assertEqual(access_policy.captured()["exception_basis"], "named_share")
        call = drive.list_calls[0]
        self.assertEqual(call["corpora"], "user")
        self.assertIn(f"'{CEO}' in owners or '{CEO}' in writers or '{CEO}' in readers", call["q"])
        self.assertIn("name = '테스트 시트'", call["q"])
        self.assertIn("trashed = false", call["q"])

    def test_named_share_follows_pages(self):
        drive = FakeDrive(my_drive_meta(), list_pages=[
            {"files": [{"id": "x"}], "nextPageToken": "p2"},
            {"files": [{"id": FILE_ID}]},
        ])
        self.authorize(drive)
        self.assertEqual(drive.list_calls[1]["pageToken"], "p2")

    def test_not_named_share_denied(self):
        drive = FakeDrive(my_drive_meta(), list_pages=[{"files": [{"id": "other"}]}])
        self.assertDenied("exception_not_named_share", lambda: self.authorize(drive))

    def test_page_limit_denies(self):
        pages = [{"files": [{"id": "x"}], "nextPageToken": f"p{i}"} for i in range(access_policy.MAX_PAGES + 5)]
        drive = FakeDrive(my_drive_meta(), list_pages=pages)
        self.assertDenied("exception_not_named_share", lambda: self.authorize(drive))
        self.assertEqual(len(drive.list_calls), access_policy.MAX_PAGES)

    def test_query_escaping(self):
        drive = FakeDrive(my_drive_meta(name="O'Brien\\시트"), list_pages=[{"files": [{"id": FILE_ID}]}])
        self.authorize(drive)
        self.assertIn("name = 'O\\'Brien\\\\시트'", drive.list_calls[0]["q"])


class DriveAccessScopeTest(PolicyFileMixin, unittest.TestCase):
    """scope=drive_access: Drive 에서 열 수 있는 문서 전부(허용 목록 무시, 차단 목록·읽기 전용 유지)."""

    def set_scope(self, **extra):
        user = {"email": CEO, "expires_at": "2027-05-31", "approval_ref": "ISMS-EXC-1", "scope": "drive_access"}
        user.update(extra)
        self.write_policy({"owner_domains": ["example.com"], "users": [user]})

    def test_shared_drive_outside_allowlist_read_allowed(self):
        self.set_scope()
        drive = FakeDrive()
        self.authorize(drive, drive_id="other-drive")
        self.assertEqual(access_policy.captured(), {
            "policy_path": "user_exception", "exception_basis": "drive_access",
            "approval_ref": "ISMS-EXC-1", "drive_id": "other-drive",
        })
        self.assertEqual(drive.list_calls, [])

    def test_shared_drive_outside_allowlist_write_denied(self):
        self.set_scope()
        self.assertDenied("not_in_allowlist", lambda: self.authorize(FakeDrive(), action="update", drive_id="other-drive"))

    def test_blocked_drive_still_denied(self):
        self.set_scope()
        self.assertDenied("blocked", lambda: self.authorize(FakeDrive(), drive_id="blocked-drive"))

    def test_named_share_scope_keeps_allowlist_for_shared_drives(self):
        self.assertDenied("not_in_allowlist", lambda: self.authorize(FakeDrive(), drive_id="other-drive"))

    def test_my_drive_any_access_allowed_without_search(self):
        self.set_scope()
        drive = FakeDrive(my_drive_meta())
        self.authorize(drive)
        self.assertEqual(access_policy.captured()["exception_basis"], "drive_access")
        self.assertEqual(drive.list_calls, [])

    def test_external_owner_denied_unless_allowed(self):
        self.set_scope()
        meta = my_drive_meta(owners=[{"emailAddress": "partner@external.example"}])
        self.assertDenied("exception_external_owner", lambda: self.authorize(FakeDrive(meta)))
        self.set_scope(allow_external_owner=True)
        access_policy.begin_capture()
        self.authorize(FakeDrive(meta))
        self.assertEqual(access_policy.captured()["exception_basis"], "drive_access")

    def test_my_drive_write_still_denied(self):
        self.set_scope()
        self.assertDenied("exception_write_not_allowed", lambda: self.authorize(FakeDrive(my_drive_meta()), action="update"))

    def test_list_uses_all_drives_and_filters(self):
        self.set_scope()
        drive = FakeDrive(list_pages=[{"files": [
            {"id": "s1", "driveId": "other-drive", "owners": []},
            {"id": "s2", "driveId": "blocked-drive", "owners": []},
            {"id": "m1", "owners": [{"emailAddress": "x@example.com"}]},
            {"id": "m2", "owners": [{"emailAddress": "x@external.example"}]},
        ]}])
        out = access_policy.list_named_share_files(drive, CEO, base_q="mimeType='m'", fields_inner="id,owners,driveId", limit=10)
        self.assertEqual([f["id"] for f in out], ["s1", "m1"])
        call = drive.list_calls[0]
        self.assertEqual(call["corpora"], "allDrives")
        self.assertTrue(call["includeItemsFromAllDrives"])
        self.assertEqual(call["q"], "mimeType='m'")  # 이름 지정 공유 조건 없음

    def test_invalid_scope_or_flag_entry_skipped(self):
        self.write_policy({"owner_domains": ["example.com"], "users": [
            {"email": CEO, "expires_at": "2027-05-31", "approval_ref": "A", "scope": "everything"},
            {"email": OTHER, "expires_at": "2027-05-31", "approval_ref": "A", "allow_external_owner": "yes"},
        ]})
        with self.assertLogs("access_policy", level="ERROR"):
            self.assertEqual(access_policy.get_exception_policy().grants, {})


class PolicyFileTest(PolicyFileMixin, unittest.TestCase):
    def test_missing_file_means_no_exception(self):
        with patch.object(access_policy.settings, "drive_exception_policy_file", "/nonexistent/x.json"):
            access_policy._cache.update(ts=0.0)
            self.assertIsNone(access_policy.get_active_grant(CEO))

    def test_invalid_json_means_no_exception(self):
        self.write_policy("{not json")
        with self.assertLogs("access_policy", level="ERROR") as logs:
            self.assertIsNone(access_policy.get_active_grant(CEO))
        self.assertTrue(any("drive_exception_config_invalid" in m for m in logs.output))

    def test_missing_owner_domains_means_no_exception(self):
        self.write_policy({"users": [{"email": CEO, "expires_at": "2027-05-31", "approval_ref": "A"}]})
        with self.assertLogs("access_policy", level="ERROR"):
            self.assertIsNone(access_policy.get_active_grant(CEO))

    def test_invalid_entries_skipped_valid_kept(self):
        self.write_policy({
            "owner_domains": ["example.com"],
            "users": [
                {"email": "a@example.com", "expires_at": "2027-05-31"},                          # approval_ref 없음
                {"email": "b@example.com", "expires_at": "never", "approval_ref": "A"},           # 무기한 불가
                {"email": "c@example.com", "expires_at": "2027-02-30", "approval_ref": "A"},      # 없는 날짜
                {"email": CEO, "expires_at": "2027-05-31", "approval_ref": "ISMS-EXC-1"},
            ],
        })
        with self.assertLogs("access_policy", level="ERROR") as logs:
            policy = access_policy.get_exception_policy()
        self.assertEqual(set(policy.grants), {CEO})
        self.assertEqual(sum("user_entry_invalid" in m for m in logs.output), 3)

    def test_expiry_is_inclusive_in_kst(self):
        self.write_policy({"owner_domains": ["example.com"],
                           "users": [{"email": CEO, "expires_at": "2026-11-04", "approval_ref": "A"}]})
        self.assertIsNotNone(access_policy.get_active_grant(CEO))
        with patch.object(access_policy, "_today_kst", return_value=date(2026, 11, 5)):
            with self.assertLogs("access_policy", level="WARNING") as logs:
                self.assertIsNone(access_policy.get_active_grant(CEO))
        self.assertTrue(any("drive_exception_expired" in m for m in logs.output))

    def test_expiring_warning_once_per_day(self):
        self.write_policy({"owner_domains": ["example.com"],
                           "users": [{"email": CEO, "expires_at": "2026-11-20", "approval_ref": "A"}]})
        with self.assertLogs("access_policy", level="WARNING") as logs:
            access_policy.get_active_grant(CEO)
            access_policy.get_active_grant(CEO)
        self.assertEqual(sum("drive_exception_expiring" in m for m in logs.output), 1)
        self.assertIn('"days_left": 16', [m for m in logs.output if "expiring" in m][0])

    def test_no_warning_when_far_from_expiry(self):
        with self.assertNoLogs("access_policy", level="WARNING"):
            self.assertIsNotNone(access_policy.get_active_grant(CEO))


class ListNamedShareTest(PolicyFileMixin, unittest.TestCase):
    def test_filters_shared_drive_and_external_owner(self):
        drive = FakeDrive(list_pages=[{"files": [
            {"id": "a", "owners": [{"emailAddress": "x@example.com"}]},
            {"id": "b", "driveId": "d1", "owners": []},
            {"id": "c", "owners": [{"emailAddress": "x@external.example"}]},
            {"id": "d", "owners": [{"emailAddress": "y@example.com"}]},
        ]}])
        out = access_policy.list_named_share_files(
            drive, CEO, base_q="mimeType='m' and trashed=false", fields_inner="id,owners,driveId", limit=10,
        )
        self.assertEqual([f["id"] for f in out], ["a", "d"])
        call = drive.list_calls[0]
        self.assertTrue(call["q"].startswith("mimeType='m' and trashed=false and ('"))
        self.assertEqual(call["fields"], "nextPageToken,files(id,owners,driveId)")

    def test_order_by_omitted_for_fulltext(self):
        drive = FakeDrive(list_pages=[{"files": []}])
        access_policy.list_named_share_files(drive, CEO, base_q="q", fields_inner="id", limit=5, order_by=None)
        self.assertNotIn("orderBy", drive.list_calls[0])
        access_policy.list_named_share_files(drive, CEO, base_q="q", fields_inner="id", limit=5)
        self.assertEqual(drive.list_calls[1]["orderBy"], "modifiedTime desc")

    def test_respects_limit(self):
        files = [{"id": str(i), "owners": [{"emailAddress": "x@example.com"}]} for i in range(5)]
        drive = FakeDrive(list_pages=[{"files": files, "nextPageToken": "more"}])
        out = access_policy.list_named_share_files(drive, CEO, base_q="q", fields_inner="id", limit=3)
        self.assertEqual(len(out), 3)
        self.assertEqual(len(drive.list_calls), 1)


class CaptureTest(unittest.TestCase):
    def test_record_without_capture_is_noop(self):
        access_policy._decision.set(None)
        access_policy.record(policy_path="x")
        self.assertEqual(access_policy.captured(), {})

    def test_capture_resets_per_call(self):
        access_policy.begin_capture()
        access_policy.record(policy_path="a", drive_id=None)
        self.assertEqual(access_policy.captured(), {"policy_path": "a"})
        access_policy.begin_capture()
        self.assertEqual(access_policy.captured(), {})


if __name__ == "__main__":
    unittest.main()
