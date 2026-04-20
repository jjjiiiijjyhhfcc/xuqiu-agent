"""
ReAct Agent Framework
Thought → Action → Observation loop with tool registry and step tracing.
"""
from __future__ import annotations

import json
import time
from dataclasses import dataclass, field
from typing import Any, Callable, Optional

from agent_app.llm_client import LLMClient


@dataclass
class Tool:
    name: str
    description: str
    fn: Callable[..., Any]
    is_async: bool = False


@dataclass
class AgentStep:
    step_num: int
    thought: str = ""
    action: str = ""
    action_input: str = ""
    observation: str = ""
    timestamp: float = 0.0

    def to_dict(self) -> dict:
        return {
            "step": self.step_num,
            "thought": self.thought,
            "action": self.action,
            "action_input": self.action_input,
            "observation": self.observation[:500],
        }


@dataclass
class AgentResult:
    answer: dict[str, Any] = field(default_factory=dict)
    steps: list[AgentStep] = field(default_factory=list)
    total_tokens: int = 0
    elapsed: float = 0.0

    def step_labels(self) -> list[str]:
        labels = []
        for s in self.steps:
            if s.action:
                labels.append(f"{s.action}({s.action_input[:30]})")
            elif s.thought:
                labels.append(s.thought[:50])
        return labels


REACT_SYSTEM = """\
You are a ReAct agent. You solve tasks by interleaving Thought, Action, and Observation steps.

Available tools:
{tool_descriptions}

Response format — reply with EXACTLY one of:

1) To use a tool:
```json
{{"thought": "I need to ...", "action": "tool_name", "action_input": "input string"}}
```

2) When you have enough info to answer:
```json
{{"thought": "I now have all info", "final_answer": {{...your structured answer...}}}}
```

Rules:
- Use ONE tool per step, then wait for Observation
- After getting an Observation, think about what to do next
- Gather enough info before giving final_answer
- final_answer must match the required output schema
- Maximum {max_steps} steps
"""


class AgentExecutor:
    def __init__(
        self,
        llm: LLMClient,
        tools: list[Tool],
        max_steps: int = 6,
        on_step: Optional[Callable[[int, str, int], None]] = None,
        on_step_detail: Optional[Callable[[dict], None]] = None,
    ):
        self.llm = llm
        self.tools = {t.name: t for t in tools}
        self.max_steps = max_steps
        self.on_step = on_step
        self.on_step_detail = on_step_detail

    def _build_system_prompt(self) -> str:
        descs = "\n".join(
            f"- {t.name}: {t.description}" for t in self.tools.values()
        )
        return REACT_SYSTEM.format(
            tool_descriptions=descs, max_steps=self.max_steps
        )

    def run(
        self,
        task: str,
        output_schema: dict[str, Any],
        context: str = "",
    ) -> AgentResult:
        t0 = time.time()
        result = AgentResult()
        system_prompt = self._build_system_prompt()

        messages = [
            {"role": "system", "content": system_prompt},
            {"role": "user", "content": self._build_task_prompt(task, output_schema, context)},
        ]

        total_tokens = 0

        for step_num in range(1, self.max_steps + 1):
            if self.on_step:
                self.on_step(step_num, f"🧠 思考中 (步骤 {step_num}/{self.max_steps})", self.max_steps)

            step = AgentStep(step_num=step_num, timestamp=time.time())

            try:
                response = self.llm.client.chat.completions.create(
                    model=self.llm.settings.default_model,
                    temperature=0.1,
                    timeout=45.0,
                    messages=messages,
                )
                content = response.choices[0].message.content or "{}"
                if response.usage:
                    total_tokens += (response.usage.prompt_tokens or 0) + (response.usage.completion_tokens or 0)

                parsed = self._parse_response(content)
            except Exception as exc:
                step.thought = f"LLM error: {exc}"
                result.steps.append(step)
                break

            step.thought = parsed.get("thought", "")

            if "final_answer" in parsed:
                step.action = "final_answer"
                result.answer = parsed["final_answer"]
                result.steps.append(step)
                if self.on_step:
                    self.on_step(step_num, "✅ 分析完成", self.max_steps)
                break

            action_name = parsed.get("action", "")
            action_input = parsed.get("action_input", "")
            step.action = action_name
            step.action_input = action_input

            if action_name not in self.tools:
                step.observation = f"Error: unknown tool '{action_name}'"
                result.steps.append(step)
                messages.append({"role": "assistant", "content": content})
                messages.append({"role": "user", "content": f"Observation: {step.observation}"})
                continue

            tool = self.tools[action_name]
            if self.on_step:
                tool_label = f"🔧 {action_name}({action_input[:25]}{'...' if len(action_input) > 25 else ''})"
                self.on_step(step_num, tool_label, self.max_steps)

            try:
                import asyncio
                if tool.is_async:
                    observation = asyncio.run(tool.fn(action_input))
                else:
                    observation = tool.fn(action_input)
                step.observation = str(observation)[:2000] if observation else "(empty)"
            except Exception as exc:
                step.observation = f"Tool error: {exc}"

            result.steps.append(step)

            if self.on_step_detail:
                self.on_step_detail(step.to_dict())

            messages.append({"role": "assistant", "content": content})
            messages.append({
                "role": "user",
                "content": f"Observation: {step.observation[:2000]}",
            })

        else:
            if not result.answer and result.steps:
                if self.on_step:
                    self.on_step(self.max_steps, "⚠️ 达到最大步骤，生成最终答案", self.max_steps)
                result.answer = self._force_final_answer(messages, output_schema)

        result.total_tokens = total_tokens
        result.elapsed = time.time() - t0
        return result

    def _build_task_prompt(self, task: str, schema: dict, context: str) -> str:
        parts = [f"Task: {task}"]
        if context:
            parts.append(f"\nContext:\n{context}")
        parts.append(f"\nRequired output schema: {json.dumps(schema, ensure_ascii=False)}")
        return "\n".join(parts)

    def _parse_response(self, content: str) -> dict:
        content = content.strip()
        import re
        fence = re.search(r"```(?:json)?\s*\n?(.*?)```", content, re.DOTALL)
        if fence:
            content = fence.group(1).strip()
        try:
            return json.loads(content)
        except json.JSONDecodeError:
            return {"thought": content, "final_answer": {"reply": content}}

    def _force_final_answer(self, messages: list, schema: dict) -> dict:
        messages_copy = messages + [{
            "role": "user",
            "content": f"You've reached the step limit. Based on all observations so far, provide your final_answer now.\nSchema: {json.dumps(schema, ensure_ascii=False)}",
        }]
        try:
            response = self.llm.client.chat.completions.create(
                model=self.llm.settings.default_model,
                temperature=0.1,
                timeout=30.0,
                messages=messages_copy,
            )
            parsed = self._parse_response(response.choices[0].message.content or "{}")
            return parsed.get("final_answer", parsed)
        except Exception:
            return {}


def build_tools_for_leads() -> list[Tool]:
    from agent_app.lead_extraction import search_ddg, crawl_url

    async def _search(query: str) -> str:
        results = await search_ddg(query, max_results=5)
        return json.dumps([{"title": r["title"], "url": r["href"], "snippet": r["body"][:150]} for r in results], ensure_ascii=False)

    async def _crawl(url: str) -> str:
        text = await crawl_url(url, timeout=12.0, max_length=3000)
        return text[:2000] if text else "(empty page)"

    return [
        Tool(name="web_search", description="Search the web. Input: search query string", fn=_search, is_async=True),
        Tool(name="crawl_page", description="Fetch and extract text from a URL. Input: URL string", fn=_crawl, is_async=True),
    ]


def build_tools_for_signals() -> list[Tool]:
    tools = build_tools_for_leads()
    return tools


def build_tools_for_email() -> list[Tool]:
    tools = build_tools_for_leads()
    return tools
