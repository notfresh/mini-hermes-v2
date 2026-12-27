#!/usr/bin/env python3
"""
stop_signal.py — 模块 6/7：停止信号（StopSignal）
====================================================

职责：回答循环里第二个问题 —— "用户喊停了没有？"

为什么单独一个模块（而不是塞进 loop_controller）：
  停止标志要被 3 个模块读（loop_controller / tool_runner / llm_client），
  还可能被**另一个线程**写（宿主 HTTP 停止接口）。
  塞进任何一个都会产生反向依赖 —— llm_client 不想认识 loop_controller。
  独立模块 = 零依赖，谁都能 import。

协作式停止（cooperative cancellation）：
  Python 无法安全地杀掉一个正在跑的工具函数或一个正在飞行的 HTTP 请求。
  所以"停止"= 置标志 + 在**下一个检查点**生效：
    - 每轮循环开头（loop_controller.should_continue）
    - 每个工具执行之间（tool_runner.execute_all）
    - 每次退避等待期间（llm_client._maybe_retry，可中断等待）
  语义要诚实：已发出的请求收不回来，但**不会**再发起新的一轮 / 新的一次工具调用。

教学要点：
  Hermes 对应: agent.interrupt() — per-thread interrupt flag，
  循环顶部检查（conversation_loop.py:720）。
  本模块把那个 flag 独立出来，并加上"可中断等待"（原版的 time.sleep
  退避是不可打断的 —— 用户喊停还得等退避睡完）。
"""

from __future__ import annotations

import threading
import time

# 停止原因常量 —— 宿主和循环都按这个字符串判断"是用户主动停的"。
STOP_REASON = "stopped_by_user"

# 可中断等待的分片粒度（秒）。越小响应越快，但唤醒次数越多。
_WAIT_SLICE = 0.1


class StopSignal:
    """线程安全的"请停下"标志。

    典型用法：
        sig = StopSignal()
        # 主线程（跑循环）
        while not sig.is_requested():
            ...
        # 另一个线程（HTTP 停止接口）
        sig.request()          # 或 sig.request("用户点了停止")
    """

    def __init__(self) -> None:
        self._requested = False
        self._reason: str = ""
        self._requested_at: float = 0.0
        self._lock = threading.Lock()
        self._wakeup = threading.Event()   # 用于打断 wait()

    # ── 写：请求停止 ────────────────────────────────────────────────────

    def request(self, reason: str = STOP_REASON) -> None:
        """请求停止。幂等 —— 重复调用只保留第一次的原因。"""
        with self._lock:
            if self._requested:
                return
            self._requested = True
            self._reason = reason
            self._requested_at = time.monotonic()
        self._wakeup.set()   # 唤醒所有在 wait() 里睡着的线程

    # ── 读：是否该停 ────────────────────────────────────────────────────

    def is_requested(self) -> bool:
        with self._lock:
            return self._requested

    def reason(self) -> str:
        with self._lock:
            return self._reason

    def requested_at(self) -> float:
        """请求停止的时刻（monotonic 时基），没请求过返回 0.0。"""
        with self._lock:
            return self._requested_at

    # ── 可中断等待 ──────────────────────────────────────────────────────

    def wait(self, timeout: float) -> bool:
        """最多睡 timeout 秒，但一收到停止请求就立刻醒。

        Returns:
            True  = 等待期间收到了停止请求
            False = 正常睡满（或超时）
        """
        if timeout <= 0:
            return self.is_requested()
        deadline = time.monotonic() + timeout
        while True:
            if self._wakeup.wait(_WAIT_SLICE):
                return True
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                return self.is_requested()

    # ── 生命周期 ────────────────────────────────────────────────────────

    def reset(self) -> None:
        """清掉停止标志（新一轮开始时用）。"""
        with self._lock:
            self._requested = False
            self._reason = ""
            self._requested_at = 0.0
        self._wakeup.clear()
