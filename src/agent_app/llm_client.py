from __future__ import annotations

import json
import re
import ssl
import time
from dataclasses import dataclass
from typing import Any, Optional

import httpx
import openai

from agent_app.config import Settings


@dataclass
class LLMUsage:
    input_tokens: int = 0
    output_tokens: int = 0


_shared_http_clients: dict[str, httpx.Client] = {}


def _get_http_client(api_base: str) -> httpx.Client:
    if api_base not in _shared_http_clients:
        ssl_context = ssl.create_default_context()
        ssl_context.minimum_version = ssl.TLSVersion.TLSv1_2
        _shared_http_clients[api_base] = httpx.Client(
            verify=ssl_context,
            trust_env=True,
            timeout=httpx.Timeout(connect=10.0, read=60.0, write=10.0, pool=10.0),
            limits=httpx.Limits(max_connections=20, max_keepalive_connections=10),
            http2=False,
        )
    return _shared_http_clients[api_base]


def _extract_json(text: str) -> str:
    text = text.strip()
    fence = re.search(r"```(?:json)?\s*\n?(.*?)```", text, re.DOTALL)
    if fence:
        return fence.group(1).strip()
    return text


class LLMClient:
    def __init__(self, settings: Settings):
        self.settings = settings
        http_client = _get_http_client(settings.api_base)
        self.client = openai.OpenAI(
            api_key=settings.api_key,
            base_url=settings.api_base,
            http_client=http_client,
        )

    def list_available_models(self) -> list[str]:
        try:
            models = self.client.models.list()
            return [m.id for m in models.data]
        except Exception:
            return []

    def generate_json(
        self,
        system_prompt: str,
        user_prompt: str,
        schema_hint: dict[str, Any],
        model: Optional[str] = None,
        retries: int = 2,
        timeout: float = 40.0,
    ) -> tuple[dict[str, Any], LLMUsage]:
        selected_model = model or self.settings.default_model
        usage = LLMUsage()
        last_error: Optional[Exception] = None

        full_system = (
            system_prompt.rstrip()
            + "\n\n请严格以JSON格式返回，不要添加任何其他文字。"
        )

        messages = [
            {"role": "system", "content": full_system},
            {
                "role": "user",
                "content": (
                    f"期望的JSON结构: {json.dumps(schema_hint, ensure_ascii=False)}"
                    f"\n\n{user_prompt}"
                ),
            },
        ]

        for attempt in range(retries + 1):
            try:
                kwargs: dict[str, Any] = dict(
                    model=selected_model,
                    temperature=0.2,
                    timeout=timeout,
                    messages=messages,
                )

                try:
                    kwargs["response_format"] = {"type": "json_object"}
                    response = self.client.chat.completions.create(**kwargs)
                    content = response.choices[0].message.content
                    if not content or content.strip() in ("", "null"):
                        raise ValueError("empty json_object response")
                except Exception:
                    kwargs.pop("response_format", None)
                    response = self.client.chat.completions.create(**kwargs)
                    content = response.choices[0].message.content

                raw = _extract_json(content or "{}")
                parsed = json.loads(raw)

                if response.usage:
                    usage.input_tokens += int(
                        getattr(response.usage, "prompt_tokens", 0) or 0
                    )
                    usage.output_tokens += int(
                        getattr(response.usage, "completion_tokens", 0) or 0
                    )
                return parsed, usage

            except json.JSONDecodeError as exc:
                last_error = exc
                if attempt < retries:
                    time.sleep(0.5 * (attempt + 1))
                    continue
                raise RuntimeError(
                    f"LLM returned invalid JSON: {exc}\nRaw: {content[:300]}"
                ) from exc
            except Exception as exc:
                last_error = exc
                if attempt < retries:
                    time.sleep(0.5 * (attempt + 1))
                    continue
                raise RuntimeError(f"LLM generate_json failed: {exc}") from exc

        raise RuntimeError(f"LLM generate_json failed: {last_error}")
