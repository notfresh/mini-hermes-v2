#!/usr/bin/env python3
"""工具白名单（per-request 工具过滤）的测试。

跑：python3 -m pytest tests/test_tool_filter.py -q
（在内核仓根目录）

测的是：ToolRunner(allowed_tools=[...]) 的三个行为
  1. schemas() 按白名单过滤 —— 白名单外的工具**不会**发给 LLM
  2. names() 同样过滤
  3. execute() 拦截白名单外的工具（模型幻觉出工具名也不能真跑）
  4. allowed_tools=None 时行为跟以前完全一样（向后兼容）
"""

import sys
import os

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from tool_runner import ToolRunner, register_external  # noqa: E402


def setup():
    """注册三个测试工具。注意 register_external 是**幂等**的
    （同名替换而不是重复 append），所以多次跑测试不会污染注册表。"""
    register_external("t_alpha", "测试工具 A", {"type": "object", "properties": {}},
                      lambda: "A")
    register_external("t_beta", "测试工具 B", {"type": "object", "properties": {}},
                      lambda: "B")
    register_external("t_gamma", "测试工具 C", {"type": "object", "properties": {}},
                      lambda: "C")


def test_no_filter_backward_compatible():
    """allowed_tools=None → 全部工具都发出去（老行为不变）。"""
    setup()
    r = ToolRunner()
    names = set(r.names())
    assert {"t_alpha", "t_beta", "t_gamma"} <= names, names
    schemas = r.schemas()
    assert len(schemas) >= 3


def test_schemas_filtered():
    """白名单外的工具**不出现在**发给 LLM 的 schema 里。"""
    setup()
    r = ToolRunner(allowed_tools=["t_alpha", "t_gamma"])
    sent = {s["function"]["name"] for s in r.schemas()}
    assert sent == {"t_alpha", "t_gamma"}, sent
    assert "t_beta" not in sent


def test_names_filtered():
    setup()
    r = ToolRunner(allowed_tools=["t_beta"])
    assert r.names() == ["t_beta"], r.names()


def test_execute_blocked_tool():
    """模型硬编一个白名单外的工具名 → 不执行，返回错误观测。"""
    setup()
    r = ToolRunner(allowed_tools=["t_alpha"])
    out = r.execute({
        "id": "call_1", "type": "function",
        "function": {"name": "t_beta", "arguments": "{}"},
    })
    assert out["role"] == "tool"
    assert "不可用" in out["content"], out["content"]
    assert out["content"] != "B", "被禁的工具**不能**真的执行"


def test_execute_allowed_tool():
    setup()
    r = ToolRunner(allowed_tools=["t_alpha"])
    out = r.execute({
        "id": "call_1", "type": "function",
        "function": {"name": "t_alpha", "arguments": "{}"},
    })
    assert out["content"] == "A", out


def test_empty_whitelist_blocks_all():
    """空白名单 = 全禁（防止宿主传了空列表导致意外放行全部）。"""
    setup()
    r = ToolRunner(allowed_tools=[])
    assert r.schemas() == []
    assert r.names() == []
    out = r.execute({
        "id": "c", "type": "function",
        "function": {"name": "t_alpha", "arguments": "{}"},
    })
    assert "不可用" in out["content"]


def test_instance_isolation():
    """两个实例的白名单互不影响（并发请求不会互相踩）。"""
    setup()
    a = ToolRunner(allowed_tools=["t_alpha"])
    b = ToolRunner(allowed_tools=["t_beta"])
    assert {s["function"]["name"] for s in a.schemas()} == {"t_alpha"}
    assert {s["function"]["name"] for s in b.schemas()} == {"t_beta"}
    c = ToolRunner()
    assert len(c.schemas()) >= 3, "不过滤的实例不受影响"


if __name__ == "__main__":
    import pytest
    sys.exit(pytest.main([__file__, "-v"]))
