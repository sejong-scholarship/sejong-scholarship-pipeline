"""로컬 파일 저장소와 변경 감지."""

import json
from datetime import UTC, date, datetime

from sejong_pipeline.sources.base import Attachment, RawNotice
from sejong_pipeline.store import FileNoticeStore, carry_over_attachments, detect_change


def _notice(body="본문", attachments=None, fetched=datetime(2026, 12, 17, tzinfo=UTC)):
    return RawNotice(source_type="sejong_board", source_id="896512", url="u", title="제목",
                     department="학생지원과", posted_at=date(2026, 11, 20), body_text=body,
                     attachments=attachments or [], fetched_at=fetched)


def test_detect_change():
    a = _notice()
    assert detect_change(None, a) == "new"
    assert detect_change(a, _notice(fetched=datetime(2027, 1, 1, tzinfo=UTC))) == "unchanged"
    assert detect_change(a, _notice(body="본문 수정")) == "changed"


def test_carry_over_keeps_previous_attachment_text_when_now_disabled():
    prev = _notice(attachments=[Attachment("a.pdf", "u1", "pdf", text="자격요건")])
    cur = _notice(attachments=[Attachment("a.pdf", "u1", "pdf", skipped_reason="disabled")])
    merged = carry_over_attachments(prev, cur)
    assert merged.attachments[0].text == "자격요건"
    assert merged.attachments[0].skipped_reason is None
    assert detect_change(prev, merged) == "unchanged"
    # 다른 첨부(URL이 다름)는 가져오지 않는다
    other = _notice(attachments=[Attachment("b.pdf", "u2", "pdf", skipped_reason="disabled")])
    assert carry_over_attachments(prev, other).attachments[0].text is None


def test_file_store_round_trip(tmp_path):
    store = FileNoticeStore(tmp_path)
    assert store.get("sejong_board", "896512") is None
    n = _notice()
    store.save(n, change="new", notice_type="application")
    path = tmp_path / "sejong_board" / "896512.json"
    record = json.loads(path.read_text(encoding="utf-8"))
    assert record["status"] == "collected"
    assert record["notice_type"] == "application"
    assert record["notice"]["content_hash"] == n.content_hash
    assert store.get("sejong_board", "896512") == n
    assert store.known_ids("sejong_board") == {"896512"}

    changed = _notice(body="본문 수정", fetched=datetime(2026, 12, 18, tzinfo=UTC))
    store.save(changed, change="changed", notice_type="application")
    record = json.loads(path.read_text(encoding="utf-8"))
    assert record["first_collected_at"] == n.fetched_at.isoformat()
    assert record["previous_hashes"] == [n.content_hash]
    assert record["notice"]["body_text"] == "본문 수정"


def test_file_store_touch_unchanged(tmp_path):
    store = FileNoticeStore(tmp_path)
    store.save(_notice(), change="new", notice_type="application")
    store.touch("sejong_board", "896512", datetime(2027, 1, 1, tzinfo=UTC))
    record = json.loads((tmp_path / "sejong_board/896512.json").read_text(encoding="utf-8"))
    assert record["last_checked_at"] == "2027-01-01T00:00:00+00:00"
    assert record["notice"]["fetched_at"] == "2026-12-17T00:00:00+00:00"


def test_file_store_rejects_path_tricks(tmp_path):
    store = FileNoticeStore(tmp_path)
    bad = _notice()
    bad.source_id = "../x"
    try:
        store.save(bad, change="new", notice_type="other")
    except ValueError:
        pass
    else:
        raise AssertionError("ValueError expected")
