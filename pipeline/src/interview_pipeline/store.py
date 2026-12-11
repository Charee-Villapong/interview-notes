"""セッション状態の永続化ストア。

SPEC ``store.py`` 契約と決定事項 8・9・10 に従う:
- ``register`` の初期状態は ``recorded`` で冪等。
- ``processing_completed`` は ``awaiting_editing`` への遷移時に立てる。
- ``SessionStore`` はインスタンス化時に既存ファイルがあれば自動で読み込む。
- ``draft_saved`` / ``final_saved`` への遷移時に日時を自動で記録する。
- ``note_published_at`` は publish の成功確認時に publish 側が記録する
  （遷移の自動記録の対象外）。
"""

from __future__ import annotations

import fcntl
import json
import os
import tempfile
from contextlib import contextmanager
from dataclasses import dataclass, field
from datetime import datetime, timezone
from pathlib import Path

from interview_pipeline.errors import InvalidTransitionError
from interview_pipeline.states import State, assert_transition, coerce_state

__all__ = [
    "InvalidTransitionError",
    "Session",
    "SessionStore",
    "update_needs_reprocess_info",
]


def _now() -> datetime:
    return datetime.now(timezone.utc)


def _datetime_to_str(value: datetime | None) -> str | None:
    if value is None:
        return None
    return value.isoformat()


def _datetime_from_str(value: str | None) -> datetime | None:
    if value is None:
        return None
    return datetime.fromisoformat(value)


def _state_to_str(value: State | None) -> str | None:
    if value is None:
        return None
    return value.value


def _state_from_str(value: str | None) -> State | None:
    if value is None:
        return None
    return coerce_state(value)


@dataclass
class Session:
    session_id: str
    state: State
    created_at: datetime
    resume_state: State | None = None
    error_kind: str | None = None
    draft_saved_at: datetime | None = None
    final_saved_at: datetime | None = None
    note_published_at: datetime | None = None
    vm_copy_deleted_at: datetime | None = None
    mac_copy_deleted_at: datetime | None = None
    processing_completed: bool = False

    def to_dict(self) -> dict:
        return {
            "session_id": self.session_id,
            "state": _state_to_str(self.state),
            "created_at": _datetime_to_str(self.created_at),
            "resume_state": _state_to_str(self.resume_state),
            "error_kind": self.error_kind,
            "draft_saved_at": _datetime_to_str(self.draft_saved_at),
            "final_saved_at": _datetime_to_str(self.final_saved_at),
            "note_published_at": _datetime_to_str(self.note_published_at),
            "vm_copy_deleted_at": _datetime_to_str(self.vm_copy_deleted_at),
            "mac_copy_deleted_at": _datetime_to_str(self.mac_copy_deleted_at),
            "processing_completed": bool(self.processing_completed),
        }

    @classmethod
    def from_dict(cls, data: dict) -> Session:
        return cls(
            session_id=data["session_id"],
            state=State(data["state"]),
            created_at=datetime.fromisoformat(data["created_at"]),
            resume_state=_state_from_str(data.get("resume_state")),
            error_kind=data.get("error_kind"),
            draft_saved_at=_datetime_from_str(data.get("draft_saved_at")),
            final_saved_at=_datetime_from_str(data.get("final_saved_at")),
            note_published_at=_datetime_from_str(data.get("note_published_at")),
            vm_copy_deleted_at=_datetime_from_str(data.get("vm_copy_deleted_at")),
            mac_copy_deleted_at=_datetime_from_str(data.get("mac_copy_deleted_at")),
            processing_completed=bool(data.get("processing_completed", False)),
        )


def update_needs_reprocess_info(
    session: Session,
    *,
    error_kind: str | None = None,
    resume_state: State | str | None = None,
) -> None:
    """既に ``needs_reprocess`` のセッションの失敗情報を直接更新する。

    状態そのものは変えず、渡された項目だけを書き換える（未指定の
    項目は保持する）。保存は呼び出し側が行う。「既に needs_reprocess
    なら遷移せず直接更新する」場合の更新規則はここに一本化し、
    ``SessionStore.transition`` の自己遷移回避と、receive / saving の
    フォールバックはすべてこの関数を通す（runner は transition 経由）。
    """
    if error_kind is not None:
        session.error_kind = error_kind
    if resume_state is not None:
        session.resume_state = coerce_state(resume_state)


@dataclass
class SessionStore:
    path: Path
    _sessions: dict[str, Session] = field(default_factory=dict, init=False, repr=False)

    def __init__(self, path: Path | str) -> None:
        self.path = Path(path)
        self._sessions: dict[str, Session] = {}
        if self.path.exists():
            self.load()

    # -- 基本操作 -----------------------------------------------------

    def register(self, session_id: str, created_at: datetime) -> Session:
        """セッションを登録する。既存なら既存を返す（冪等）。"""
        with self._locked():
            # 他プロセスの登録・遷移を上書きしないよう、ロック下で
            # ディスク側を正として取り込む
            self._refresh_locked()
            existing = self._sessions.get(session_id)
            if existing is not None:
                return existing
            session = Session(
                session_id=session_id,
                state=State.RECORDED,
                created_at=created_at,
            )
            self._sessions[session_id] = session
            self._write_locked()
            return session

    def get(self, session_id: str) -> Session:
        try:
            return self._sessions[session_id]
        except KeyError:
            raise KeyError(f"unknown session: {session_id}") from None

    def all(self) -> list[Session]:
        return list(self._sessions.values())

    def transition(
        self,
        session_id: str,
        dst: State | str,
        *,
        error_kind: str | None = None,
        resume_state: State | str | None = None,
    ) -> Session:
        """遷移検証つきで状態を更新し、保存する。"""
        with self._locked():
            self._refresh_locked()
            return self._transition_locked(
                session_id,
                dst,
                error_kind=error_kind,
                resume_state=resume_state,
            )

    def _transition_locked(
        self,
        session_id: str,
        dst: State | str,
        *,
        error_kind: str | None = None,
        resume_state: State | str | None = None,
    ) -> Session:
        session = self.get(session_id)
        dst_state = coerce_state(dst)
        # needs_reprocess に既にいる状態で再度失敗を記録する場合は、
        # 状態そのものは変えずに error_kind / resume_state だけ更新する。
        if (
            session.state is State.NEEDS_REPROCESS
            and dst_state is State.NEEDS_REPROCESS
        ):
            update_needs_reprocess_info(
                session, error_kind=error_kind, resume_state=resume_state
            )
            self._write_locked()
            return session

        assert_transition(session.state, dst_state)

        if dst_state is State.NEEDS_REPROCESS:
            update_needs_reprocess_info(
                session, error_kind=error_kind, resume_state=resume_state
            )
        elif session.state is State.NEEDS_REPROCESS:
            # 復帰時は失敗情報をクリアする。
            session.error_kind = None
            session.resume_state = None

        session.state = dst_state

        if dst_state is State.DRAFT_SAVED and session.draft_saved_at is None:
            session.draft_saved_at = _now()
        if dst_state is State.FINAL_SAVED and session.final_saved_at is None:
            session.final_saved_at = _now()
        if dst_state is State.AWAITING_EDITING:
            session.processing_completed = True

        self._write_locked()
        return session

    # -- 永続化 -------------------------------------------------------

    @contextmanager
    def _locked(self):
        """sessions.json への排他ロック（親ディレクトリへの flock）。

        複数プロセスが同時に読み書きすると後勝ちで他方の登録が消えるため、
        読み込み・マージ・書き込みをこのロックの下で行う。ロック用
        ファイルを残さないよう、親ディレクトリ自体に flock する
        （save の os.replace で sessions.json の inode が変わるため、
        ファイル自体への flock は使えない）。
        """
        self.path.parent.mkdir(parents=True, exist_ok=True)
        dir_fd = os.open(self.path.parent, os.O_RDONLY)
        try:
            fcntl.flock(dir_fd, fcntl.LOCK_EX)
            try:
                yield
            finally:
                fcntl.flock(dir_fd, fcntl.LOCK_UN)
        finally:
            os.close(dir_fd)

    def _read_disk_sessions(self) -> dict[str, Session]:
        if not self.path.exists():
            return {}
        text = self.path.read_text(encoding="utf-8").strip()
        if not text:
            return {}
        payload = json.loads(text)
        if isinstance(payload, dict):
            items = payload.get("sessions", [])
        elif isinstance(payload, list):
            items = payload
        else:
            items = []
        sessions: dict[str, Session] = {}
        for item in items:
            session = Session.from_dict(item)
            sessions[session.session_id] = session
        return sessions

    def _refresh_locked(self) -> None:
        """ディスク側を正として取り込む（ロック下で呼ぶ）。

        ただし publish / guards が遷移前にメモリ上のセッションへ直接
        記録する日時（note_published_at 等）は、ディスク側が未記録なら
        メモリ側の値を残す。状態そのものはディスク側を正とする。
        呼び出し側が保持する Session オブジェクトの同一性は保つ
        （フィールドをその場で書き換える）。
        """
        for session_id, disk_session in self._read_disk_sessions().items():
            memory_session = self._sessions.get(session_id)
            if memory_session is None:
                self._sessions[session_id] = disk_session
                continue
            for field_name in (
                "draft_saved_at",
                "final_saved_at",
                "note_published_at",
                "vm_copy_deleted_at",
                "mac_copy_deleted_at",
            ):
                if getattr(disk_session, field_name) is None:
                    setattr(
                        disk_session,
                        field_name,
                        getattr(memory_session, field_name),
                    )
            disk_session.processing_completed = (
                disk_session.processing_completed or memory_session.processing_completed
            )
            memory_session.__dict__.update(disk_session.__dict__)

    def save(self) -> None:
        with self._locked():
            # ロック下でディスク側を読み直し、他プロセスが登録した
            # セッションを消さないようマージする（同一 ID はメモリ側優先。
            # 削除 API は無いため、ディスク側にだけある行は保持してよい）
            merged = self._read_disk_sessions()
            merged.update(self._sessions)
            self._sessions = merged
            self._write_locked()

    def _write_locked(self) -> None:
        payload = {
            "sessions": [session.to_dict() for session in self._sessions.values()]
        }
        text = json.dumps(payload, ensure_ascii=False, indent=2)
        # 直接上書きすると書き込み途中の終了でファイルが壊れるため、
        # 同じディレクトリの一時ファイルへ書いてから os.replace で
        # 原子的に差し替える。
        fd, tmp_name = tempfile.mkstemp(
            dir=self.path.parent, prefix=self.path.name + ".", suffix=".tmp"
        )
        try:
            with os.fdopen(fd, "w", encoding="utf-8") as handle:
                handle.write(text)
            os.replace(tmp_name, self.path)
        except BaseException:
            Path(tmp_name).unlink(missing_ok=True)
            raise

    def load(self) -> None:
        with self._locked():
            self._sessions = self._read_disk_sessions()
