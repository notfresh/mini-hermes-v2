#!/usr/bin/env python3
"""
progress_reporter.py — 模块 7/7：进度汇报（ProgressReporter）
================================================================

职责：任务跑超过阈值（默认 5 秒）时，**主动**向用户汇报执行过程和进度。

为什么必须是后台线程（而不是主循环里的检查点）：
  检查点式汇报只在主循环跑到下一轮时才发事件。而"卡住"恰恰发生在一
  次长时间的网络请求里 —— 一次 LLM 请求 30 秒、或一个 git 命令跑 20 秒，
  期间主循环**根本走不到**下一个检查点。用户干等 30 秒才收到第一条
  进度 —— 正好是这个需求要解决的场景。

  所以：ProgressReporter 起一个后台 ticker 线程，按固定间隔发事件；
  主循环只负责**更新事实**（现在在做什么、跑到第几轮、调了几次工具）。
  两边通过一个共享的 ProgressState 交换数据，线程安全。

职责边界（重要）：
  内核只报**自己知道的事实** —— 轮次 / 工具调用数 / 耗时 / 当前动作。
  内核**不**决定措辞、不决定怎么展示（气泡？卡片？语音？）。
  措辞与展示归宿主（gitchat 的 /api/progress + 前端）。
  理由：内核是给多个宿主复用的，让它管文案会逼着每个宿主去适配内核的文案。

事件形状（dict，字段稳定）：
    {
      "elapsed_s": 12.4,        # 任务已跑多久
      "turn": 3,                # 第几轮"思考→调工具"
      "api_calls": 4,           # 发了几次 LLM 请求
      "tool_calls": 9,          # 执行了几次工具
      "current_action": "调用工具 git_log",   # 当前在做什么（人话）
      "phase": "tool",          # llm / tool / idle
      "stopped": False,         # 用户是否已请求停止
    }
"""

from __future__ import annotations

import threading
import time
from typing import Callable, Optional

# 默认阈值：5 秒。宿主可覆盖（gitchat 用 5，rag-on-book 用 5）。
DEFAULT_THRESHOLD_S = 5.0
# ticker 间隔：超时后每 2 秒汇报一次。
DEFAULT_TICK_S = 2.0


class ProgressState:
    """线程安全的事实快照容器。

    主循环写（update），ticker 线程读（snapshot）。
    字段都是"内核知道的事实"，不含任何文案。
    """

    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._turn = 0
        self._api_calls = 0
        self._tool_calls = 0
        self._phase = "idle"           # idle / llm / tool
        self._current_action = ""     # 当前动作的人话描述
        self._stopped = False

    def update(
        self,
        *,
        turn: Optional[int] = None,
        api_calls: Optional[int] = None,
        tool_calls: Optional[int] = None,
        phase: Optional[str] = None,
        current_action: Optional[str] = None,
        stopped: Optional[bool] = None,
    ) -> None:
        with self._lock:
            if turn is not None:
                self._turn = turn
            if api_calls is not None:
                self._api_calls = api_calls
            if tool_calls is not None:
                self._tool_calls = tool_calls
            if phase is not None:
                self._phase = phase
            if current_action is not None:
                self._current_action = current_action
            if stopped is not None:
                self._stopped = stopped

    def snapshot(self) -> dict:
        with self._lock:
            return {
                "turn": self._turn,
                "api_calls": self._api_calls,
                "tool_calls": self._tool_calls,
                "phase": self._phase,
                "current_action": self._current_action,
                "stopped": self._stopped,
            }


class ProgressReporter:
    """超时自动汇报器。

    Args:
        on_progress: 回调，收到一个事件 dict。
        threshold_s: 超过多少秒才开始汇报（默认 5）。
        tick_s: 汇报间隔（默认 2 秒）。
        is_stopped: 可选回调，返回 True 表示任务已被叫停 —— 停了就不该再汇报。
    """

    def __init__(
        self,
        on_progress: Optional[Callable[[dict], None]] = None,
        threshold_s: float = DEFAULT_THRESHOLD_S,
        tick_s: float = DEFAULT_TICK_S,
        is_stopped: Optional[Callable[[], bool]] = None,
    ):
        self.on_progress = on_progress
        self.threshold_s = threshold_s
        self.tick_s = tick_s
        self.is_stopped = is_stopped

        self.state = ProgressState()
        self._started_at = 0.0
        self._thread: Optional[threading.Thread] = None
        self._stop = threading.Event()

        # 统计：汇报了几次（宿主可展示"已汇报 N 次"）
        self.reports_sent = 0

    # ── 生命周期 ────────────────────────────────────────────────────────

    def start(self) -> "ProgressReporter":
        """开始计时并起后台 ticker。"""
        self._started_at = time.monotonic()
        self._stop.clear()
        self._thread = threading.Thread(
            target=self._tick_loop, name="progress-reporter", daemon=True
        )
        self._thread.start()
        return self

    def stop(self) -> None:
        """停止 ticker（任务结束时调用）。"""
        self._stop.set()
        t = self._thread
        if t is not None and t.is_alive():
            t.join(timeout=1.0)
        self._thread = None

    def __enter__(self) -> "ProgressReporter":
        return self.start()

    def __exit__(self, *exc) -> None:
        self.stop()

    # ── 主循环侧：更新事实 ──────────────────────────────────────────────

    def update(self, **kwargs) -> None:
        """主循环更新当前状态（线程安全）。"""
        self.state.update(**kwargs)

    # ── ticker 线程 ─────────────────────────────────────────────────────

    def _tick_loop(self) -> None:
        while not self._stop.wait(self.tick_s):
            elapsed = time.monotonic() - self._started_at
            # 未到阈值 → 继续等（不发事件）
            if elapsed < self.threshold_s:
                continue
            # 已被叫停 → 别再汇报了（用户已经知道）
            if self.is_stopped is not None and self.is_stopped():
                continue
            if self.on_progress is None:
                continue
            snap = self.state.snapshot()
            snap["elapsed_s"] = round(elapsed, 1)
            try:
                self.on_progress(snap)
                self.reports_sent += 1
            except Exception:
                # 汇报失败绝不能拖垮主任务 —— 用户界面挂了也要让任务跑完
                pass

    # ── 查询 ────────────────────────────────────────────────────────────

    def elapsed_s(self) -> float:
        if not self._started_at:
            return 0.0
        return round(time.monotonic() - self._started_at, 1)

    def snapshot(self) -> dict:
        """当前状态 + 已耗时（宿主主动拉取时用）。"""
        snap = self.state.snapshot()
        snap["elapsed_s"] = self.elapsed_s()
        snap["reports_sent"] = self.reports_sent
        return snap
