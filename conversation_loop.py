#!/usr/bin/env python3
"""
conversation_loop.py — 核心骨架：ConversationLoop
====================================================

Hermes 对应: agent/conversation_loop.py 的 run_conversation()
            （588~5781 行，共 5194 行）

这是 MinimalAgentV2 的"窄腰"——所有入口最终都汇聚到这里。
本文件刻意保持**骨架级精简**：所有防御逻辑被拆到 5 个模块里，
循环本身只剩"决策 + 编排"，不直接碰任何细节。

  模块对照表：
    TurnContext      → 回合准备（本骨架 run() 开头调用一次）
    LoopController   → 还继续吗？（while 条件）
    LLMClient        → 发请求 + 重试 + 错误分类（complete 一行搞定）
    ToolRunner       → 执行工具 + 结果回填
    MessageStore     → 消息增删改查 + 压缩
    StopSignal       → 用户喊停了吗？（协作式停止标志）
    ProgressReporter → 跑太久自动汇报进度（后台 ticker 线程）

设计原则（对应 Hermes AGENTS.md 的 "narrow waist"）：
  骨架不增删逻辑，只做编排；具体策略全部委托给模块。
  未来若要换实现（LangGraph / 并发工具 / 流式），改模块，不动骨架。

2026-12-27 新增两项内核能力（用户体验关键）：
  1. 进度汇报：任务超过 5 秒，自动向用户汇报执行过程和进度。
     汇报由**后台线程**驱动（ProgressReporter），不是主循环检查点 ——
     因为"卡住"恰恰发生在一次长请求里，主循环走不到下一个检查点。
  2. 主动停止：宿主可从任意线程请求停止，循环在下一个检查点停下。
"""

from __future__ import annotations

import pathlib
from typing import Any, Callable, Optional

from llm_client import LLMClient, LLMError, normalize_assistant_message
from loop_controller import LoopController
from message_store import MessageStore
from progress_reporter import DEFAULT_THRESHOLD_S, ProgressReporter
from skill_registry import SkillRegistry
from stop_signal import STOP_REASON, StopSignal
from tool_runner import ToolRunner
from turn_context import build_initial_messages, sanitize_user_message


class ConversationLoop:
    """核心循环骨架。一次 run() = 一个完整回合（可能多轮工具调用）。

    Args:
        llm: 模型客户端
        tools: 工具执行器
        controller: 循环控制器（轮数/预算/中断）
        skills: 技能注册表（技能框架挂载点；None = 不启用技能框架）
        max_context_tokens: 触发压缩的 token 阈值
        verbose: 打印详细调试信息
        on_progress: 进度回调。收到事件 dict（见 progress_reporter.py）。
        progress_threshold_s: 超过多少秒开始汇报（默认 5）。
        stop_signal: 停止标志。宿主持有它即可从别的线程 request()。
    """

    def __init__(
        self,
        llm: LLMClient,
        tools: ToolRunner,
        controller: Optional[LoopController] = None,
        skills: Optional[SkillRegistry] = None,
        max_context_tokens: int = 8000,
        verbose: bool = False,
        on_progress: Optional[Callable[[dict], None]] = None,
        progress_threshold_s: float = DEFAULT_THRESHOLD_S,
        stop_signal: Optional[StopSignal] = None,
    ):
        self.llm = llm
        self.tools = tools
        self.controller = controller or LoopController(max_turns=10, verbose=verbose)
        self.skills = skills
        # 技能框架：bootstrap 注入状态（每会话只注入一次"技能总开关"）
        self._bootstrap_injected = False
        self.max_context_tokens = max_context_tokens
        self.verbose = verbose
        self.stats = {"api_calls": 0, "tool_calls": 0, "compressions": 0}

        # ── 停止标志（单一来源）────────────────────────────────────
        # 三个消费者（controller / tool_runner / llm_client）共用同一个标志。
        # 优先用宿主传进来的；没有就用 controller 自带的（保证 controller
        # 和 tools 看到的是同一个 —— 不然停止会失效）。
        self.stop_signal = stop_signal or getattr(self.controller, "stop_signal", None) or StopSignal()
        # 把同一个标志分发给消费者（幂等，覆盖宿主自建 controller 的情况）
        # 注意：只在对方**已有** stop_signal 属性时才覆盖 —— 假 LLM（测试替身）
        # 可能压根没这个属性，硬塞会污染宿主自己的类。
        for obj in (self.tools, self.llm, self.controller):
            if hasattr(obj, "stop_signal"):
                obj.stop_signal = self.stop_signal

        # ── 进度汇报 ───────────────────────────────────────────────
        # on_progress 是可选的 —— 不传就完全不启动 ticker（零开销）。
        self.on_progress = on_progress
        self.progress_threshold_s = progress_threshold_s
        self.progress_reporter: Optional[ProgressReporter] = None

    # ── 对外唯一入口 ────────────────────────────────────────────────────

    def run(
        self,
        user_message: Any,
        system_prompt: Optional[str] = None,
        initial_messages: Optional[list[dict]] = None,
    ) -> dict:
        """执行一个完整回合。

        Args:
            user_message: 用户输入（str 或多模态 parts 列表）
            system_prompt: 覆盖默认系统提示词（可选）
            initial_messages: 初始消息列表（用于恢复 session）

        Returns:
            {"final_response": str, "messages": [...], "api_calls": int,
             "tool_calls": int, "exit_reason": str, "error": str|None}
        """
        # ── 进度汇报：起 ticker（不传 on_progress 就完全不起，零开销）──
        self._start_progress()

        # ── 回合准备（只做一次）───────────────────────────────────────
        if initial_messages is not None:
            # 恢复 session：追加用户消息
            messages = MessageStore(list(initial_messages))  # 拷贝避免修改原数据
            messages.append({"role": "user", "content": sanitize_user_message(user_message)})
        else:
            clean_message = sanitize_user_message(user_message)
            # 技能框架注入（宿主对"外来技能包"的约定适配）：
            #   index     = 技能索引列表（Hermes 式 <available_skills> 块）
            #   bootstrap = "技能总开关"全文（仅当技能包自带 using-superpowers
            #               且本会话还没注入过——Superpowers 式启动注入）
            skills_index = self.skills.index_text() if self.skills else ""
            skill_bootstrap = self._build_bootstrap()
            messages = MessageStore(
                build_initial_messages(
                    clean_message,
                    self.tools.schemas(),
                    system_prompt_override=system_prompt,
                    skill_bootstrap=skill_bootstrap,
                    skills_index=skills_index,
                )
            )
            # 注入标记：system 消息带 origin（会话恢复时据此跳过重复注入）
            if skill_bootstrap:
                messages.all()[0]["origin"] = {"kind": "injection", "variant": "plugin_session_start"}
        self.controller.reset()

        # ── 核心循环（骨架）───────────────────────────────────────────
        # try/finally：保证 ticker 一定被关掉（所有 return 路径都覆盖）。
        try:
            while self.controller.should_continue():
                self.controller.record_turn()
                self._report(turn=self.stats["api_calls"] + 1, phase="llm",
                             current_action="正在思考下一步")

                # 1. 发请求（重试/错误分类在 LLMClient 内部）
                try:
                    response = self.llm.complete(
                        messages.all(),
                        tools=self.tools.schemas(),
                    )
                except LLMError as e:
                    return self._error_result(messages, e)

                self.stats["api_calls"] += 1
                assistant = normalize_assistant_message(response.choices[0].message)

                # 2. 有工具调用 → 执行 → 回填 → 继续
                if assistant.get("tool_calls"):
                    messages.append_assistant_with_tool_calls(assistant)
                    tool_names = [tc.get("function", {}).get("name", "?")
                                  for tc in assistant["tool_calls"]]
                    # 报**包含本批**的工具数 —— 报执行前的旧值会慢一拍
                    self._report(phase="tool",
                                 tool_calls=self.stats["tool_calls"] + len(tool_names),
                                 current_action="正在调用工具 " + "、".join(tool_names[:3]))
                    results = self.tools.execute_all(assistant["tool_calls"])
                    for r in results:
                        messages.append(r)
                    self.stats["tool_calls"] += len(results)

                    # 3. 超长压缩（MessageStore 内部处理）
                    if messages.compress_if_needed(self.max_context_tokens):
                        self.stats["compressions"] += 1
                    continue

                # 4. 没有工具调用 → 最终回答
                #    先把 assistant 消息存进 messages —— 否则 result["messages"]
                #    缺最后这条，宿主存回 session 后下一轮就丢了 agent 的回答
                #    (多轮上下文只剩用户提问，agent 会"忘记"自己说过什么)。
                messages.append(assistant)
                return self._success_result(messages, assistant)

            # 循环退出（预算/上限/中断/停止）
            return self._timeout_result(messages)
        finally:
            self._stop_progress()

    # ── 进度汇报（2026-12-27 新增）─────────────────────────────────────

    def _start_progress(self) -> None:
        """起进度 ticker（只在宿主传了 on_progress 时起 —— 零开销默认）。"""
        if self.on_progress is None:
            return
        self.progress_reporter = ProgressReporter(
            on_progress=self.on_progress,
            threshold_s=self.progress_threshold_s,
            is_stopped=self.stop_signal.is_requested,
        ).start()

    def _stop_progress(self) -> None:
        """关 ticker（run() 的 finally 里调用）。"""
        if self.progress_reporter is not None:
            self.progress_reporter.stop()
            self.progress_reporter = None

    def _report(self, **kwargs) -> None:
        """更新进度事实（主循环侧写，ticker 线程侧读）。"""
        if self.progress_reporter is not None:
            self.progress_reporter.update(**kwargs)

    # ── 技能框架：bootstrap 注入（宿主约定适配）──────────────────────────

    def _build_bootstrap(self) -> str:
        """生成"技能总开关"文本；本会话已注入过则返回空串。

        约定优于配置：外部技能包若自带 bootstrap 技能（commit 3 协议：
        任何 using-* 前缀），宿主就在会话开始时把它注入
        （<EXTREMELY_IMPORTANT> 包裹），强制模型"先查技能再行动"。
        多 plugin 时每个 bootstrap 都注入，按 plugin name 字典序排列。
        对应：
          - Superpowers hooks/session-start（bootstrap 注入脚本）
          - Kimi Code plugin-session-start.ts（sessionStart 技能注入）
        去重：_bootstrap_injected 标记 + 会话恢复时消息里的 origin 标记。
        """
        if self.skills is None or self._bootstrap_injected:
            return ""

        bootstraps = self.skills.bootstraps()
        if not bootstraps:
            return ""

        self._bootstrap_injected = True
        out = (
            "<EXTREMELY_IMPORTANT>\n"
            "You have plugin bootstrap skills installed.\n"
            "Below is the full content of each plugin's 'using-*' skill — these "
            "are your introductions to using those plugins' capabilities.\n\n"
        )
        for bs in bootstraps:
            content = pathlib.Path(bs["path"]).read_text(encoding="utf-8")
            out += f"--- {bs['name']} ---\n{content}\n\n"
        out += "</EXTREMELY_IMPORTANT>"
        return out

    # ── 结果组装 ────────────────────────────────────────────────────────

    def _success_result(self, messages: MessageStore, assistant: dict) -> dict:
        return {
            "final_response": assistant.get("content") or "",
            "messages": messages.snapshot(),
            "api_calls": self.stats["api_calls"],
            "tool_calls": self.stats["tool_calls"],
            "exit_reason": "completed",
            "error": None,
            "stopped": False,
        }

    def _timeout_result(self, messages: MessageStore) -> dict:
        reason = self.controller.exit_reason() or "max_turns_reached"
        # 用户主动停止 → 单独的 final_response（不是"达到上限"）
        # 语义要诚实：被停了就是被停了，别装作跑完了。
        if reason == STOP_REASON:
            final = "（已被用户停止）"
        else:
            final = f"(达到上限：{reason}，未获得最终回复)"
        return {
            "final_response": final,
            "messages": messages.snapshot(),
            "api_calls": self.stats["api_calls"],
            "tool_calls": self.stats["tool_calls"],
            "exit_reason": reason,
            "error": reason,
            "stopped": reason == STOP_REASON,
        }

    def _error_result(self, messages: MessageStore, err: LLMError) -> dict:
        # LLMError("stopped") 是"用户喊停"，不是真错误 —— 归到停止态。
        stopped = err.category == "stopped"
        return {
            "final_response": ("（已被用户停止）" if stopped else f"⚠️ {err}"),
            "messages": messages.snapshot(),
            "api_calls": self.stats["api_calls"],
            "tool_calls": self.stats["tool_calls"],
            "exit_reason": (STOP_REASON if stopped else f"error:{err.category}"),
            "error": None if stopped else str(err),
            "stopped": stopped,
        }
