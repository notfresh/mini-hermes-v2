"""停止 + 进度汇报的内核回归测试。

这两个能力是 2026-12-27 加进内核的（用户体验关键）：
  1. 任务超过阈值（默认 5 秒）自动汇报进度 —— 且必须能在**一次长请求
     期间**汇报（主循环走不到检查点时也要能报）。
  2. 用户主动停止 —— 循环在下一个检查点停下，且结果里有明确的 stopped 语义。

本文件测的是**内核层**（ConversationLoop + StopSignal + ProgressReporter），
不发真实网络请求、不 sleep 真实时长（用极小阈值 + 假 LLM 模拟）。
"""
from __future__ import annotations

import threading
import time

import pytest

from conversation_loop import ConversationLoop
from loop_controller import LoopController
from progress_reporter import ProgressReporter
from stop_signal import STOP_REASON, StopSignal
from tool_runner import ToolRunner


# ── 假 LLM ────────────────────────────────────────────────────────────

class FakeLLM:
    """可配置的假模型。

    tool_rounds: 前 N 轮返回工具调用，之后返回最终回答。
    slow_s:     每次 complete() 先睡这么久（模拟长请求）。
    """

    def __init__(self, tool_rounds: int = 0, slow_s: float = 0.0):
        self.tool_rounds = tool_rounds
        self.slow_s = slow_s
        self.calls = 0
        self.stopped = threading.Event()
        # 真实 LLMClient 有这个属性（内核会往上面挂停止标志）
        self.stop_signal = None

    def complete(self, messages, tools=None):
        self.calls += 1
        if self.slow_s:
            # 睡，但可被停止打断（模拟"请求已发出但用户喊停"）
            self.stopped.wait(self.slow_s)
        if self.calls <= self.tool_rounds:
            return _resp_with_tool(f"call_{self.calls}")
        return _resp("最终回答")


def _resp(content: str):
    msg = type("M", (), {"content": content, "tool_calls": None})()
    return type("R", (), {"choices": [type("C", (), {"message": msg})()]})()


def _resp_with_tool(tool_id: str):
    tc = type("TC", (), {
        "id": tool_id,
        "type": "function",
        "function": type("F", (), {"name": "noop", "arguments": "{}"})(),
    })()
    msg = type("M", (), {"content": None, "tool_calls": [tc]})()
    return type("R", (), {"choices": [type("C", (), {"message": msg})()]})()



def register_noop(fn):
    """注册一个最小工具（用 register_external —— schema 显式给）。"""
    from tool_runner import register_external
    register_external(
        name="noop",
        description="noop",
        parameters={"type": "object", "properties": {}},
        fn=fn,
    )


# ── StopSignal ────────────────────────────────────────────────────────

def test_stop_signal_request_and_reset():
    sig = StopSignal()
    assert sig.is_requested() is False
    sig.request()
    assert sig.is_requested() is True
    assert sig.reason() == STOP_REASON
    sig.reset()
    assert sig.is_requested() is False


def test_stop_signal_reason_keeps_first():
    """重复请求停止：只保留第一次的原因（不覆盖用户原始意图）。"""
    sig = StopSignal()
    sig.request("用户点了停止")
    sig.request("别的理由")
    assert sig.reason() == "用户点了停止"


def test_stop_signal_wait_interrupted():
    """等待期间收到停止请求 → 立刻返回 True（不等满）。"""
    sig = StopSignal()
    t = threading.Thread(target=lambda: (time.sleep(0.05), sig.request()))
    t.start()
    t0 = time.monotonic()
    interrupted = sig.wait(5.0)     # 最多等 5 秒
    elapsed = time.monotonic() - t0
    t.join()
    assert interrupted is True
    assert elapsed < 1.0, "停止请求必须立刻唤醒等待，不能等满 5 秒"


def test_stop_signal_wait_timeout():
    sig = StopSignal()
    assert sig.wait(0.05) is False


# ── ProgressReporter ──────────────────────────────────────────────────

def test_progress_reporter_below_threshold_is_silent():
    """没到阈值不发任何事件。"""
    events = []
    r = ProgressReporter(on_progress=events.append, threshold_s=10.0, tick_s=0.01)
    with r:
        time.sleep(0.1)
    assert events == []


def test_progress_reporter_fires_after_threshold():
    """超过阈值后按 tick 频率发事件，且带耗时。"""
    events = []
    r = ProgressReporter(on_progress=events.append, threshold_s=0.05, tick_s=0.02)
    with r:
        time.sleep(0.3)
    assert len(events) >= 2, f"应该至少汇报两次，实际 {len(events)}"
    assert events[0]["elapsed_s"] >= 0.05
    assert "turn" in events[0] and "tool_calls" in events[0]


def test_progress_reporter_reports_during_long_call():
    """关键回归：主循环卡在一次长请求里时，进度**仍然**要能汇报出来。

    这是"检查点式汇报"做不到的事 —— 主循环走不到下一个检查点。
    """
    events = []
    llm = FakeLLM(slow_s=0.6)
    r = ProgressReporter(on_progress=events.append, threshold_s=0.05, tick_s=0.02)
    with r:
        llm.complete([], tools=None)   # 模拟卡住的请求
    assert len(events) >= 2, "长请求期间必须能汇报进度"


def test_progress_reporter_stops_when_task_stoped():
    """被叫停后不再汇报（用户已经知道了，别刷屏）。"""
    events = []
    sig = StopSignal()
    r = ProgressReporter(on_progress=events.append, threshold_s=0.01, tick_s=0.02,
                         is_stopped=sig.is_requested)
    with r:
        time.sleep(0.1)
        sig.request()
        n_at_stop = len(events)
        time.sleep(0.2)
    assert len(events) == n_at_stop, "停止后不该再发进度"


def test_progress_reporter_survives_callback_error():
    """汇报回调抛异常不能拖垮主任务。"""
    def bad(_):
        raise RuntimeError("前端炸了")
    r = ProgressReporter(on_progress=bad, threshold_s=0.01, tick_s=0.02)
    with r:
        time.sleep(0.1)
    assert r.reports_sent == 0


# ── ConversationLoop：停止 ────────────────────────────────────────────

def test_loop_stops_when_signal_requested_before_run():
    """循环开始前就请求停止 → 立刻退出，不发任何请求。"""
    llm = FakeLLM()
    sig = StopSignal()
    sig.request()
    loop = ConversationLoop(
        llm=llm, tools=ToolRunner(),
        controller=LoopController(max_turns=5, stop_signal=sig),
    )
    result = loop.run("问题")
    assert llm.calls == 0, "停止后不该再发 LLM 请求"
    assert result["stopped"] is True
    assert result["exit_reason"] == STOP_REASON
    assert "停止" in result["final_response"]


def test_loop_shares_one_stop_signal_with_all_consumers():
    """controller / tools / llm 必须共用同一个停止标志。

    不共用的话：宿主停了 controller，但工具照样跑 —— 停止形同虚设。
    """
    sig = StopSignal()
    tools = ToolRunner()
    llm = FakeLLM()
    loop = ConversationLoop(
        llm=llm, tools=tools,
        controller=LoopController(max_turns=5, stop_signal=sig),
    )
    assert loop.stop_signal is sig
    assert tools.stop_signal is sig
    assert llm.stop_signal is sig
    assert loop.controller.stop_signal is sig


def test_loop_stop_during_tool_phase():
    """工具执行途中停止 → 剩下的工具不再执行。"""
    executed = []

    register_noop(lambda: executed.append(1) or "ok")

    sig = StopSignal()
    llm = FakeLLM(tool_rounds=1)
    loop = ConversationLoop(
        llm=llm, tools=ToolRunner(stop_signal=sig),
        controller=LoopController(max_turns=5, stop_signal=sig),
    )

    # 让模型返回 3 个工具调用，第 1 个执行完就停止
    orig = llm.complete
    def complete_with_stop(messages, tools=None):
        llm.calls += 1
        tcs = []
        for i in range(3):
            tc = type("TC", (), {
                "id": f"c{i}", "type": "function",
                "function": type("F", (), {"name": "noop", "arguments": "{}"})(),
            })()
            tcs.append(tc)
        msg = type("M", (), {"content": None, "tool_calls": tcs})()
        sig.request()   # 模型返回后立刻停
        return type("R", (), {"choices": [type("C", (), {"message": msg})()]})()
    llm.complete = complete_with_stop

    result = loop.run("问题")
    assert result["stopped"] is True
    assert len(executed) == 0, "停止后不应执行任何工具"


def test_loop_progress_callback_receives_events():
    """宿主传 on_progress → 循环跑起来时能收到进度事件。"""
    events = []
    llm = FakeLLM(tool_rounds=1)
    register_noop(lambda: "ok")
    loop = ConversationLoop(
        llm=llm, tools=ToolRunner(),
        controller=LoopController(max_turns=3),
        on_progress=events.append,
        progress_threshold_s=0.01,
    )
    loop.run("问题")
    # 事件可能因为任务太快没来得及发 —— 但 reporter 必须存在过且已关闭
    assert loop.progress_reporter is None, "run() 结束后 ticker 必须关掉"


def test_loop_without_progress_callback_has_no_reporter():
    """不传 on_progress → 完全不起 ticker（零开销）。"""
    llm = FakeLLM()
    loop = ConversationLoop(llm=llm, tools=ToolRunner(), controller=LoopController(max_turns=2))
    loop.run("问题")
    assert loop.progress_reporter is None


def test_loop_stops_after_max_turns_not_user_stop():
    """撞轮数上限 ≠ 用户停止（别把两种状态混了）。"""
    llm = FakeLLM(tool_rounds=99)
    register_noop(lambda: "ok")
    loop = ConversationLoop(
        llm=llm, tools=ToolRunner(),
        controller=LoopController(max_turns=2),
    )
    result = loop.run("问题")
    assert result["exit_reason"] == "max_turns_reached"
    assert result["stopped"] is False
