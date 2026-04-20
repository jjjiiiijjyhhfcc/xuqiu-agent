"""
MCP (Model Context Protocol) 客户端模块
用于连接外部 MCP 服务器获取搜索/抓取能力
"""
from __future__ import annotations

import asyncio
import json
import ssl
from typing import Any, Optional

import httpx

# TLS 1.2 强制
_ssl_context = ssl.create_default_context()
_ssl_context.minimum_version = ssl.TLSVersion.TLSv1_2

# MCP 服务器配置
MCP_CONFIG = {
    "fetch": {
        "type": "sse",
        "url": "https://mcp.api-inference.modelscope.net/7089bd4b2daa4a/sse",
    },
    "bing_search": {
        "type": "streamable_http",
        "url": "https://mcp.api-inference.modelscope.net/mcp",
    },
}


class MCPClient:
    """简化的 MCP 客户端，支持 streamable_http 类型的服务器"""

    def __init__(self, server_name: str = "bing_search"):
        config = MCP_CONFIG.get(server_name, {})
        self.url = config.get("url", "")
        self.server_type = config.get("type", "streamable_http")
        self._initialized = False
        self._session_id: Optional[str] = None

    async def _send_json_rpc(self, method: str, params: dict = None, timeout: float = 30.0) -> dict:
        """发送 JSON-RPC 请求"""
        payload = {
            "jsonrpc": "2.0",
            "id": 1,
            "method": method,
        }
        if params is not None:
            payload["params"] = params

        async with httpx.AsyncClient(
            timeout=httpx.Timeout(timeout),
            verify=_ssl_context,
            trust_env=False,
        ) as client:
            try:
                r = await client.post(self.url, json=payload)
                r.raise_for_status()
                return r.json()
            except httpx.TimeoutException:
                return {"error": {"message": "Request timeout"}}
            except Exception as e:
                return {"error": {"message": str(e)}}

    async def initialize(self) -> bool:
        """初始化 MCP 连接"""
        if self._initialized:
            return True

        result = await self._send_json_rpc(
            "initialize",
            {
                "protocolVersion": "2024-11-05",
                "capabilities": {},
                "clientInfo": {"name": "sales-outreach-copilot", "version": "1.0.0"},
            },
        )

        if "error" in result:
            return False

        self._initialized = True
        return True

    async def call_tool(self, tool_name: str, arguments: dict = None) -> dict:
        """调用 MCP 工具"""
        if not self._initialized:
            await self.initialize()

        result = await self._send_json_rpc(
            "tools/call",
            {
                "name": tool_name,
                "arguments": arguments or {},
            },
        )

        return result


# ── 同步封装用于后台任务 ────────────────────────────────────────────────────────


def call_mcp_fetch(url: str, max_length: int = 5000, start_index: int = 0) -> str:
    """
    使用 MCP fetch 工具抓取网页内容
    返回 markdown 格式的文本
    """
    client = MCPClient(server_name="fetch")

    async def _fetch():
        await client.initialize()
        result = await client.call_tool("fetch", {
            "url": url,
            "max_length": max_length,
            "start_index": start_index,
        })
        return result

    try:
        # Use asyncio.run() to create a fresh event loop - this is the safest approach
        # for synchronous code that needs to run async operations
        result = asyncio.run(_fetch())

        if "error" in result:
            return f"Error: {result['error'].get('message', 'Unknown error')}"

        # 解析结果
        content = result.get("content", [])
        if isinstance(content, list):
            return "\n".join(item.get("text", "") for item in content if isinstance(item, dict))
        return str(result.get("content", ""))
    except Exception as e:
        return f"Error: {str(e)}"


def call_mcp_bing_search(query: str, count: int = 10) -> list[dict]:
    """
    使用 MCP bing_search 工具搜索
    返回搜索结果列表
    """
    client = MCPClient(server_name="bing_search")

    async def _search():
        await client.initialize()
        result = await client.call_tool("bing_search", {
            "query": query,
            "count": count,
        })
        return result

    try:
        result = asyncio.run(_search())

        if "error" in result:
            return []

        # 解析结果
        content = result.get("content", [])
        if isinstance(content, list):
            return [
                {
                    "title": item.get("title", ""),
                    "href": item.get("url", item.get("href", "")),
                    "body": item.get("snippet", item.get("body", "")),
                }
                for item in content
                if isinstance(item, dict)
            ]
        return []
    except Exception:
        return []


# ── 异步版本用于 FastAPI 路由 ───────────────────────────────────────────────────


async def async_call_mcp_fetch(url: str, max_length: int = 5000, start_index: int = 0) -> str:
    """异步版本 - 使用 MCP fetch 工具抓取网页内容"""
    client = MCPClient(server_name="fetch")
    await client.initialize()
    result = await client.call_tool("fetch", {
        "url": url,
        "max_length": max_length,
        "start_index": start_index,
    })

    if "error" in result:
        return f"Error: {result['error'].get('message', 'Unknown error')}"

    content = result.get("content", [])
    if isinstance(content, list):
        return "\n".join(item.get("text", "") for item in content if isinstance(item, dict))
    return str(result.get("content", ""))


async def async_call_mcp_bing_search(query: str, count: int = 10) -> list[dict]:
    """异步版本 - 使用 MCP bing_search 工具搜索"""
    client = MCPClient(server_name="bing_search")
    await client.initialize()
    result = await client.call_tool("bing_search", {
        "query": query,
        "count": count,
    })

    if "error" in result:
        return []

    content = result.get("content", [])
    if isinstance(content, list):
        return [
            {
                "title": item.get("title", ""),
                "href": item.get("url", item.get("href", "")),
                "body": item.get("snippet", item.get("body", "")),
            }
            for item in content
            if isinstance(item, dict)
        ]
    return []
