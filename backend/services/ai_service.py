from __future__ import annotations

import base64
import json
import re
import time
from typing import Any

import httpx

from backend.config import DEFAULT_PERSONA_PROMPT


def _is_local_endpoint(base_url: str) -> bool:
    low = base_url.lower()
    return "127.0.0.1" in low or "localhost" in low


def _uses_completion_tokens_only(model: str) -> bool:
    low = model.strip().lower()
    return any(tok in low for tok in ("gpt-5", "gpt-6", "o1-", "o3-", "o4-", "/o1", "/o3", "/o4")) or low in {
        "o1",
        "o3",
        "o4",
    }


def _build_chat_payload(
    model: str,
    messages: list[dict[str, Any]],
    max_output_tokens: int,
    temperature: float | None = None,
) -> dict[str, Any]:
    clean_model = model.strip()
    payload: dict[str, Any] = {"model": clean_model, "messages": messages}
    if _uses_completion_tokens_only(clean_model):
        payload["max_completion_tokens"] = max(512, max_output_tokens)
    else:
        payload["max_tokens"] = max_output_tokens
        if temperature is not None:
            payload["temperature"] = temperature
    return payload


async def _post_chat_completions(
    client: httpx.AsyncClient,
    endpoint: str,
    headers: dict[str, str],
    payload: dict[str, Any],
) -> httpx.Response:
    resp = await client.post(endpoint, headers=headers, json=payload)
    if resp.status_code == 400 and ("max_completion_tokens" in resp.text or "temperature" in resp.text):
        retry_payload = dict(payload)
        if "max_tokens" in retry_payload:
            retry_payload["max_completion_tokens"] = max(512, int(retry_payload.pop("max_tokens")))
        retry_payload.pop("temperature", None)
        resp = await client.post(endpoint, headers=headers, json=retry_payload)
    return resp


async def test_ai_connection(
    base_url: str,
    api_key: str,
    model: str,
    *,
    system_prompt: str = "",
    sample_comment: str = "",
) -> tuple[bool, str]:
    if not base_url.strip() or not model.strip():
        return False, "请先填写 Base URL 和模型名称"
    effective_key = api_key.strip() or ("ollama" if _is_local_endpoint(base_url) else "")
    if not effective_key:
        return False, "请先填写 API Key（本地 Ollama 可留空）"

    started = time.perf_counter()
    if sample_comment.strip():
        try:
            intent, reply = await generate_ai_reply(
                base_url=base_url,
                api_key=effective_key,
                model=model,
                system_prompt=system_prompt,
                note_title="秋日美拉德风衣 AI 穿搭分享",
                comment_text=sample_comment.strip(),
            )
            ms = int((time.perf_counter() - started) * 1000)
            return True, f"试跑成功 ({ms}ms) · 识别意图 [{intent}] · 生成回复：{reply}"
        except Exception as exc:
            return False, f"试跑失败：{exc}"

    endpoint = base_url.rstrip("/") + "/chat/completions"
    headers = {"Authorization": f"Bearer {effective_key}", "Content-Type": "application/json"}
    payload = _build_chat_payload(
        model,
        [{"role": "user", "content": "请回复两个字：正常"}],
        max_output_tokens=64,
        temperature=0.1,
    )
    try:
        async with httpx.AsyncClient(timeout=20.0) as client:
            resp = await _post_chat_completions(client, endpoint, headers, payload)
            if resp.status_code >= 400:
                return False, f"接口返回错误 ({resp.status_code}): {resp.text[:220]}"
            data = resp.json()
            msg = data["choices"][0]["message"]
            text = (msg.get("content") or msg.get("reasoning_content") or "").strip()
            ms = int((time.perf_counter() - started) * 1000)
            return True, f"连接成功 ({ms}ms)，模型返回：{text or '(空响应)'}"
    except Exception as exc:
        return False, f"请求异常：{exc}"


async def generate_ai_reply(
    *,
    base_url: str,
    api_key: str,
    model: str,
    system_prompt: str,
    note_title: str,
    comment_text: str,
    channel: str = "comment",
    known_link_hint: str = "",
    screenshot_bytes: bytes | None = None,
    use_vision: bool = False,
) -> tuple[str, str]:
    """
    Calls OpenAI-compatible Chat Completions API.
    Returns (intent_type, reply_text).
    """
    endpoint = base_url.rstrip("/") + "/chat/completions"
    effective_key = api_key.strip() or ("ollama" if _is_local_endpoint(base_url) else "")
    headers = {"Authorization": f"Bearer {effective_key}", "Content-Type": "application/json"}

    persona = system_prompt.strip() or DEFAULT_PERSONA_PROMPT
    instruction = (
        f"{persona}\n\n"
        "请判断粉丝互动意图并生成一条适合发在小红书上的自然回复。\n"
        "严格返回 JSON 格式：{\"intent\": \"LINK_REQUEST|AI_TOOL_QUERY|PRAISE_CHAT|IGNORE_RISK\", \"reply\": \"回复文本\"}。\n"
        "注意：不要使用外部网址、微信、淘宝等违禁引流词；如果对方是广告或恶意攻击，intent 设为 IGNORE_RISK 且 reply 留空。"
    )

    user_prompt = (
        f"互动场景：{'私信' if channel == 'dm' else '笔记评论区'}\n"
        f"当前笔记标题：{note_title or 'AI穿搭日常分享'}\n"
        f"粉丝留言：{comment_text}\n"
    )
    if known_link_hint:
        user_prompt += f"已知该穿搭对应的同款引导信息：{known_link_hint}\n"

    user_content: Any
    if use_vision and screenshot_bytes:
        b64 = base64.b64encode(screenshot_bytes).decode("ascii")
        user_content = [
            {"type": "text", "text": user_prompt},
            {"type": "image_url", "image_url": {"url": f"data:image/jpeg;base64,{b64}"}},
        ]
    else:
        user_content = user_prompt

    payload = _build_chat_payload(
        model,
        [
            {"role": "system", "content": instruction},
            {"role": "user", "content": user_content},
        ],
        max_output_tokens=240,
        temperature=0.7,
    )

    async with httpx.AsyncClient(timeout=25.0) as client:
        resp = await _post_chat_completions(client, endpoint, headers, payload)
        resp.raise_for_status()
        content = (resp.json()["choices"][0]["message"].get("content") or "").strip()

    # Parse JSON even if wrapped in markdown code fence
    cleaned = re.sub(r"^```(?:json)?\s*|\s*```$", "", content, flags=re.IGNORECASE | re.DOTALL).strip()
    try:
        parsed = json.loads(cleaned)
        intent = str(parsed.get("intent", "PRAISE_CHAT")).upper()
        reply = str(parsed.get("reply", "")).strip()
        if intent not in {"LINK_REQUEST", "AI_TOOL_QUERY", "PRAISE_CHAT", "IGNORE_RISK"}:
            intent = "PRAISE_CHAT"
        return intent, reply
    except Exception:
        return "PRAISE_CHAT", cleaned[:120]
