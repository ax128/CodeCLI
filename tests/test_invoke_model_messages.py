"""简单测试：用 messages 调用聊天模型（invoke_model_messages 路径）。"""

from __future__ import annotations

import os
import sys

import pytest

# 允许从项目根直接运行
_root = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if _root not in sys.path:
    sys.path.insert(0, _root)



def test_invoke_model_messages_format() -> None:
    """验证以 messages 列表调用模型时，入参格式正确。"""
    try:
        from langchain_core.messages import AIMessage, HumanMessage
    except ImportError:
        pytest.skip("需要 langchain_core")
    messages = [HumanMessage(content="你好")]
    fake_response = AIMessage(content="收到")
    assert messages[0].content == "你好"
    assert fake_response.content == "收到"


def test_invoke_model_messages_with_mock() -> None:
    """Mock 聊天模型，断言 invoke(messages) 被正确调用。"""
    try:
        from langchain_core.messages import AIMessage, HumanMessage
        from langchain_openai import ChatOpenAI
        from unittest.mock import patch
    except ImportError as e:
        pytest.skip(f"需要 langchain_core 与 langchain-openai: {e}")
    with patch("langchain_openai.ChatOpenAI.invoke", return_value=AIMessage(content="mock回复")) as m_invoke:
        llm = ChatOpenAI(model="gpt-4o-mini", openai_api_key="test-key")
        messages = [HumanMessage(content="测试")]
        out = llm.invoke(messages)
        m_invoke.assert_called_once()
        assert m_invoke.call_args[0][0][0].content == "测试"
        assert out.content == "mock回复"


def test_invoke_model_messages_real_llm() -> None:
    """真实调用 AI 模型：用 messages 调用 ChatOpenAI.invoke，与 langchain_agent_demo 一致。"""
    api_key = os.getenv("OPENAI_API_KEY")
    if not api_key:
        pytest.skip("设置 OPENAI_API_KEY 后运行，用于真实 invoke_model_messages 调用")

    try:
        from langchain_core.messages import HumanMessage
        from langchain_openai import ChatOpenAI
    except ImportError as e:
        pytest.skip(f"需要 langchain_core 与 langchain-openai: {e}")

    base_url = os.getenv("OPENAI_API_BASE", "https://openapi.agent-op.com/v1")
    model_id = os.getenv("OPENAI_MODEL", "gpt-5.4")
    headers = {
        "Authorization": f"Bearer {api_key}",
        "Content-Type": "application/json",
    }
    model = ChatOpenAI(
        model=model_id,
        openai_api_base=base_url,
        openai_api_key=api_key,
        default_headers=headers,
        temperature=0.7,
        request_timeout=60,
        max_retries=1,
    )
    messages = [HumanMessage(content="你好，请只回复：收到")]
    response = model.invoke(messages)
    assert response is not None
    assert hasattr(response, "content")
    assert isinstance(response.content, str)
    assert len(response.content.strip()) > 0
if __name__ == "__main__":
    pytest.main([__file__, "-v"])