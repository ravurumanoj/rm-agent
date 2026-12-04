from __future__ import annotations

import threading
from collections import deque
from datetime import datetime, timezone
from typing import Any

from app.constants import HISTORY_BLOCK_MAX_CONTENT_LEN
from app.utils.datetime_utils import format_timestamp
from app.utils.logger import logger


class InMemoryCheckpointer:
    """Process-local in-memory checkpoint store for orchestration state."""

    def __init__(self, *, max_sessions: int = 2000, max_turns_per_session: int = 50) -> None:
        self._max_sessions = max(1, max_sessions)
        self._max_turns_per_session = max(1, max_turns_per_session)
        self._snapshots: dict[str, dict[str, Any]] = {}
        self._history: dict[str, deque[dict[str, str]]] = {}
        self._session_order: deque[str] = deque()
        self._lock = threading.RLock()

    def _touch_session(self, session_id: str) -> None:
        if session_id in self._session_order:
            try:
                self._session_order.remove(session_id)
            except ValueError:
                pass
        self._session_order.append(session_id)

        while len(self._session_order) > self._max_sessions:
            evicted = self._session_order.popleft()
            snapshot = self._snapshots.pop(evicted, None) or {}
            self._history.pop(evicted, None)
            logger.warning(
                "[MEMORY] session_evicted session_id=%s max_sessions=%s pending_clarification_lost=%s",
                evicted, self._max_sessions, bool(snapshot.get("pending_clarification")),
            )

    def save_snapshot(self, session_id: str, snapshot: dict[str, Any]) -> None:
        if not session_id.strip():
            logger.debug("[MEMORY] snapshot_not_saved reason=no_session_id")
            return
        with self._lock:
            self._touch_session(session_id)
            self._snapshots[session_id] = {
                "session_id": session_id,
                "updated_at": datetime.now(timezone.utc).isoformat(),
                **snapshot,
            }
            sessions = len(self._session_order)
        logger.debug(
            "[MEMORY] snapshot_saved session_id=%s keys=%s pending_clarification=%s sessions_held=%s/%s",
            session_id, sorted(snapshot), bool(snapshot.get("pending_clarification")), sessions, self._max_sessions,
        )

    def load_snapshot(self, session_id: str) -> dict[str, Any]:
        if not session_id.strip():
            return {}
        with self._lock:
            value = self._snapshots.get(session_id) or {}
            snapshot = dict(value)
        logger.debug(
            "[MEMORY] snapshot_loaded session_id=%s found=%s updated_at=%s",
            session_id, bool(snapshot), snapshot.get("updated_at", "-"),
        )
        return snapshot

    def append_turn(self, session_id: str, *, user_message: str, assistant_message: str) -> None:
        if not session_id.strip():
            return
        with self._lock:
            self._touch_session(session_id)
            turns = self._history.setdefault(session_id, deque(maxlen=self._max_turns_per_session))
            at = datetime.now(timezone.utc).isoformat()  # when the turn happened, shown in the history block
            turns.append({"role": "user", "content": user_message, "at": at})
            turns.append({"role": "assistant", "content": assistant_message, "at": at})
            held = len(turns)
        logger.debug(
            "[MEMORY] turn_appended session_id=%s messages_held=%s/%s user_chars=%s assistant_chars=%s",
            session_id, held, self._max_turns_per_session, len(user_message), len(assistant_message),
        )

    def get_recent_history(self, session_id: str, max_turns: int = 3) -> list[dict[str, str]]:
        if not session_id.strip():
            return []
        with self._lock:
            turns = list(self._history.get(session_id, []))
        if not turns:
            return []
        if max_turns < 1:
            max_turns = 1
        return turns[-(max_turns * 2) :]

    def build_history_block(self, session_id: str, max_turns: int = 3) -> str:
        recent = self.get_recent_history(session_id, max_turns=max_turns)
        if not recent:
            logger.debug(
                "[MEMORY] history_block_empty session_id=%s; this process has no record of earlier turns", session_id
            )
            return ""
        lines = ["Recent conversation:"]
        for entry in recent:
            role = "User" if entry.get("role") == "user" else "Assistant"
            content = str(entry.get("content", "")).strip().replace("\n", " ")
            if len(content) > HISTORY_BLOCK_MAX_CONTENT_LEN:
                content = content[: HISTORY_BLOCK_MAX_CONTENT_LEN - 3] + "..."
            sent_at = format_timestamp(entry.get("at", ""))  # same prefix as the Unique history block
            lines.append(f"  [{sent_at}] {role}: {content}" if sent_at else f"  {role}: {content}")
        block = "\n".join(lines) + "\n\n"
        logger.debug(
            "[MEMORY] history_block_built session_id=%s messages=%s max_turns=%s chars=%s",
            session_id, len(recent), max_turns, len(block),
        )
        return block

    def clear_session(self, session_id: str) -> None:
        with self._lock:
            had = self._snapshots.pop(session_id, None) is not None
            self._history.pop(session_id, None)
            try:
                self._session_order.remove(session_id)
            except ValueError:
                pass
        logger.info("[MEMORY] session_cleared session_id=%s had_snapshot=%s", session_id, had)

    def reset_all(self) -> None:
        with self._lock:
            sessions = len(self._session_order)
            self._snapshots.clear()
            self._history.clear()
            self._session_order.clear()
        logger.info("[MEMORY] reset sessions_dropped=%s", sessions)


in_memory_checkpointer = InMemoryCheckpointer()
