#!/usr/bin/env python3
"""
task_registry.py — 模块 8/8：任务登记表（TaskRegistry）
=========================================================

职责：让宿主能管住"正在跑的任务"—— 知道有哪些在跑、拉它们的进度、喊停它们。

为什么需要：
  内核的停止能力是**协作式**的 —— 宿主要能喊停，必须持有那个
  StopSignal 标志，并且它得活到任务结束。
  所以宿主需要一张表：task_id → TaskEntry（StopSignal + 进度快照）。

  没有这张表，宿主的 /api/stop 就不知道该喊停谁。

为什么放内核（而不是各宿主各写一份）：
  单一来源。gitchat 和 rag-on-book 都要这个能力 ——
  两份实现 = 两份要同步修的 bug（Q1 单一来源）。
  内核本来就是"所有入口汇聚的窄腰"，任务生命周期管理属于这里。

职责边界：
  - 只存**运行中**的任务。任务结束就摘掉（不留垃圾）。
  - 进度快照存**最后一条**（宿主轮询拉最新的）。
  - 不做持久化 —— 进程重启后运行中的任务本来就没了。

并发：
  宿主是多线程的（Flask threaded=True），所以：
  - 登记/查询用一把锁
  - 进度快照写入用每条 entry 自己的锁（不同任务不互相阻塞）
"""

from __future__ import annotations

import threading
import time
from typing import Any, Optional

from stop_signal import STOP_REASON, StopSignal


class TaskEntry:
    """一次运行的状态。"""

    def __init__(self, task_id: str, session_id: str = "", meta: Optional[dict] = None):
        self.task_id = task_id
        self.session_id = session_id
        self.meta = meta or {}
        self.stop_signal = StopSignal()
        self.started_at = time.time()

        self._lock = threading.Lock()
        self._progress: Optional[dict] = None
        self._finished = False

    # ── 进度快照 ────────────────────────────────────────────────────────

    def set_progress(self, event: dict) -> None:
        """记录一条进度（内核 on_progress 回调里调）。"""
        with self._lock:
            self._progress = dict(event)

    def progress(self) -> Optional[dict]:
        with self._lock:
            return dict(self._progress) if self._progress else None

    def mark_finished(self) -> None:
        with self._lock:
            self._finished = True

    def is_finished(self) -> bool:
        with self._lock:
            return self._finished

    def elapsed_s(self) -> float:
        return round(time.time() - self.started_at, 1)

    # ── 停止 ────────────────────────────────────────────────────────────

    def stop(self, reason: str = STOP_REASON) -> None:
        """喊停（另一个线程调）。"""
        self.stop_signal.request(reason)

    def stopped(self) -> bool:
        return self.stop_signal.is_requested()


class TaskRegistry:
    """所有在跑任务的登记表。"""

    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._tasks: dict[str, TaskEntry] = {}

    def create(
        self,
        session_id: str = "",
        meta: Optional[dict] = None,
        task_id: Optional[str] = None,
    ) -> TaskEntry:
        """登记一个新任务，返回 entry（entry.stop_signal 就是内核要用的那个）。

        Args:
            task_id: 客户端生成的 id。**重要**：宿主的 ask 接口通常是阻塞的 ——
                    响应回来之前前端拿不到任何 id，也就无法拉进度、无法喊停。
                    所以让前端先生成 id 带过来，它在发请求那一刻就知道 task_id，
                    进度和停止都能在任务跑的过程中用上。
                    None = 服务端自己生成（前端不关心进度时的用法）。
        """
        if not task_id:
            task_id = f"task_{int(time.time() * 1000)}_{id(self) & 0xffff:04x}"
        entry = TaskEntry(task_id, session_id, meta)
        with self._lock:
            self._tasks[task_id] = entry
        return entry

    def get(self, task_id: str) -> Optional[TaskEntry]:
        with self._lock:
            return self._tasks.get(task_id)

    def finish(self, task_id: str) -> None:
        """任务结束 → 从表里摘掉。"""
        with self._lock:
            entry = self._tasks.pop(task_id, None)
        if entry is not None:
            entry.mark_finished()

    def active_count(self) -> int:
        with self._lock:
            return len(self._tasks)

    def latest_for_session(self, session_id: str) -> Optional[TaskEntry]:
        """某个会话最近一次运行（前端没记住 task_id 时的兜底）。"""
        with self._lock:
            candidates = [e for e in self._tasks.values() if e.session_id == session_id]
        if not candidates:
            return None
        return max(candidates, key=lambda e: e.started_at)

    def snapshot(self) -> list[dict]:
        """全部在跑任务的快照（给宿主的 /api/progress 一次拉全）。"""
        with self._lock:
            entries = list(self._tasks.values())
        out = []
        for e in entries:
            snap: dict[str, Any] = {
                "task_id": e.task_id,
                "session_id": e.session_id,
                "elapsed_s": e.elapsed_s(),
                "stopped": e.stopped(),
            }
            if e.meta:
                snap["meta"] = e.meta
            p = e.progress()
            if p:
                snap["progress"] = p
            out.append(snap)
        return out
