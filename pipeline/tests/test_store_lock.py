"""sessions.json のファイルロック（排他制御）の回帰テスト。"""

from datetime import datetime, timezone

from interview_pipeline.store import SessionStore

NOW = datetime(2026, 12, 11, tzinfo=timezone.utc)


def test_stale_store_register_does_not_lose_other_registration(tmp_path):
    path = tmp_path / "sessions.json"
    store_a = SessionStore(path)
    store_b = SessionStore(path)  # A の登録前に開いた古いストア
    store_a.register("a", NOW)
    store_b.register("b", NOW)
    ids = {s.session_id for s in SessionStore(path).all()}
    assert ids == {"a", "b"}


def test_register_is_idempotent_across_stores(tmp_path):
    path = tmp_path / "sessions.json"
    store_a = SessionStore(path)
    store_b = SessionStore(path)
    first = store_a.register("x", NOW)
    store_a.transition("x", "transfer_pending")
    again = store_b.register("x", NOW)
    assert again.created_at == first.created_at
    assert again.state.value == "transfer_pending"


def test_save_merges_disk_only_sessions(tmp_path):
    path = tmp_path / "sessions.json"
    store_a = SessionStore(path)
    store_b = SessionStore(path)
    store_a.register("a", NOW)
    store_b.save()  # 古いメモリで保存しても A の登録を消さない
    ids = {s.session_id for s in SessionStore(path).all()}
    assert ids == {"a"}


def test_no_lock_file_left_behind(tmp_path):
    path = tmp_path / "sessions.json"
    SessionStore(path).register("a", NOW)
    assert [p.name for p in tmp_path.iterdir()] == ["sessions.json"]
