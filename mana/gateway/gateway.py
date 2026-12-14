#!/usr/bin/env python3
"""ManaBot model gateway: an OpenAI-compatible API in front of Mana's model router.

OpenBot (Pi or OpenCode harness) talks to it as a custom OpenAI-compatible endpoint.
GPT models pass through to Mana's OpenAI router; Claude models are translated to
Anthropic Messages; Gemini models are translated to Google's generateContent. Pi, with the ManaBot extension (mana/pi), sends Claude models in
Anthropic's own format to /v1/messages, which passes them through untranslated.
Mana credits pay for every call; no provider key is needed.
"""
import asyncio, json, os, secrets, sys, time, uuid
from collections import OrderedDict
from pathlib import Path

from aiohttp import web, ClientSession, ClientTimeout, TCPConnector

import mana_router
sys.path.insert(0, str(Path(__file__).resolve().parent))
import accounts

HOME = Path(os.environ.get("MANABOT_HOME", "/workspace/manabot"))
STATE = HOME / "gateway-state"
STATE.mkdir(parents=True, exist_ok=True)
KEY_FILE = STATE / "key"
STATS_FILE = STATE / "stats.json"
THINKING_FILE = STATE / "thinking-cache.json"
OWNER_UID = os.environ.get("MANABOT_OWNER_UID", "")

if not KEY_FILE.exists():
    KEY_FILE.write_text(secrets.token_urlsafe(32))
    KEY_FILE.chmod(0o600)
GATEWAY_KEY = KEY_FILE.read_text().strip()

_ADAPTIVE = ["low", "medium", "high", "xhigh", "max"]
_GEMINI = ["low", "medium", "high"]
# Only models Mana's router serves (checked live 15 Dec 2026). GPT models that always reason (gpt-6.x Astra, gpt-6.1/6.2
# Sol) are left out: OpenAI refuses function tools with reasoning on /chat/completions, the only chat path the router
# offers. Claude 4.5 models think with a fixed budget ("budget": True) instead of adaptive thinking.
MODELS = [
    {"id": "claude-sonnet-5-5", "name": "Claude Sonnet 5.5", "family": "anthropic", "context": 400000, "max_output": 64000, "efforts": ["low", "medium", "high", "xhigh", "max"], "image": True},
    {"id": "claude-opus-5-5", "name": "Claude Opus 5.5", "family": "anthropic", "context": 400000, "max_output": 64000, "efforts": ["low", "medium", "high", "xhigh", "max"], "image": True},
    {"id": "claude-fable-5-2", "name": "Claude Fable 5.2", "family": "anthropic", "context": 400000, "max_output": 64000, "efforts": ["low", "medium", "high", "xhigh", "max"], "image": True},
    {"id": "claude-haiku-5-5", "name": "Claude Haiku 5.5", "family": "anthropic", "context": 200000, "max_output": 64000, "efforts": ["low", "medium", "high"], "image": True},
    {"id": "gpt-6-sol", "name": "GPT-6 Sol", "family": "openai", "context": 400000, "max_output": 128000, "efforts": [], "image": True},
    {"id": "gpt-6.1-terra", "name": "GPT-6.1 Terra", "family": "openai", "context": 400000, "max_output": 128000, "efforts": [], "image": True},
    {"id": "gpt-6-luna", "name": "GPT-6 Luna", "family": "openai", "context": 400000, "max_output": 128000, "efforts": [], "image": True},
    {"id": "gpt-5.6-sol", "name": "GPT-5.6 Sol", "family": "openai", "context": 400000, "max_output": 128000, "efforts": [], "image": True},
    {"id": "claude-fable-5-1", "name": "Claude Fable 5.1", "family": "anthropic", "context": 400000, "max_output": 64000, "efforts": _ADAPTIVE, "image": True},
    {"id": "claude-fable-5", "name": "Claude Fable 5", "family": "anthropic", "context": 400000, "max_output": 64000, "efforts": _ADAPTIVE, "image": True},
    {"id": "claude-opus-5", "name": "Claude Opus 5", "family": "anthropic", "context": 400000, "max_output": 64000, "efforts": _ADAPTIVE, "image": True},
    {"id": "claude-sonnet-5", "name": "Claude Sonnet 5", "family": "anthropic", "context": 400000, "max_output": 64000, "efforts": _ADAPTIVE, "image": True},
    {"id": "claude-opus-4-8", "name": "Claude Opus 4.8", "family": "anthropic", "context": 200000, "max_output": 64000, "efforts": _ADAPTIVE, "image": True},
    {"id": "claude-opus-4-7", "name": "Claude Opus 4.7", "family": "anthropic", "context": 200000, "max_output": 64000, "efforts": _ADAPTIVE, "image": True},
    {"id": "claude-opus-4-5", "name": "Claude Opus 4.5", "family": "anthropic", "context": 200000, "max_output": 64000, "efforts": ["high"], "budget": True, "image": True, "upstream": "claude-opus-4-5-20251101"},
    {"id": "claude-haiku-4-5", "name": "Claude Haiku 4.5", "family": "anthropic", "context": 200000, "max_output": 64000, "efforts": ["high"], "budget": True, "image": True},
    {"id": "gpt-5.6-terra", "name": "GPT-5.6 Terra", "family": "openai", "context": 400000, "max_output": 128000, "efforts": [], "image": True},
    {"id": "gpt-5.6-luna", "name": "GPT-5.6 Luna", "family": "openai", "context": 400000, "max_output": 128000, "efforts": [], "image": True},
    {"id": "gpt-5.5", "name": "GPT-5.5", "family": "openai", "context": 400000, "max_output": 128000, "efforts": [], "image": True},
    {"id": "gpt-5.4", "name": "GPT-5.4", "family": "openai", "context": 400000, "max_output": 128000, "efforts": [], "image": True},
    {"id": "gpt-5.4-nano", "name": "GPT-5.4 Nano", "family": "openai", "context": 400000, "max_output": 128000, "efforts": [], "image": True},
    {"id": "gemini-3.1-pro-preview", "name": "Gemini 3.1 Pro", "family": "gemini", "context": 1048576, "max_output": 65536, "efforts": _GEMINI, "image": True},
    {"id": "gemini-3.8-flash", "name": "Gemini 3.8 Flash", "family": "gemini", "context": 1048576, "max_output": 65536, "efforts": _GEMINI, "image": True},
    {"id": "gemini-3.5-flash-lite", "name": "Gemini 3.5 Flash Lite", "family": "gemini", "context": 1048576, "max_output": 65536, "efforts": _GEMINI, "image": True},
]
# Router provider per model family: a model is offered only while some account holds that provider's pass.
PROVIDER_OF = {"anthropic": "anthropic", "openai": "openai", "gemini": "gemini"}
BY_ID = {m["id"]: m for m in MODELS}

STOP_REASONS = {"end_turn": "stop", "stop_sequence": "stop", "tool_use": "tool_calls", "max_tokens": "length", "refusal": "content_filter", "pause_turn": "stop"}


class Stats:
    def __init__(self):
        try:
            self.data = json.loads(STATS_FILE.read_text())
        except Exception:
            self.data = {"models": {}, "since": int(time.time() * 1000)}
        self.dirty = False

    def record(self, model, ok, prompt=0, completion=0, cached=0, error=None):
        acct = accounts.ACCOUNT.get() or accounts.LOCAL
        per = self.data.setdefault("accounts", {}).setdefault(acct, {})
        for m in (self.data["models"].setdefault(model, {"requests": 0, "errors": 0, "prompt": 0, "completion": 0, "cached": 0}),
                  per.setdefault(model, {"requests": 0, "errors": 0, "prompt": 0, "completion": 0, "cached": 0})):
            m["requests"] += 1
            m["prompt"] += prompt
            m["completion"] += completion
            m["cached"] += cached
            if not ok:
                m["errors"] += 1
            self.data["lastError"] = {"at": int(time.time() * 1000), "model": model, "error": str(error)[:400]}
        self.data["lastRequestAt"] = int(time.time() * 1000)
        self.dirty = True

    def flush(self):
        if self.dirty:
            tmp = STATS_FILE.with_suffix(".tmp")
            tmp.write_text(json.dumps(self.data))
            tmp.replace(STATS_FILE)
            self.dirty = False


class ThinkingCache:
    LIMIT = 2000

    def __init__(self):
        self.items = OrderedDict()
        try:
            for k, v in json.loads(THINKING_FILE.read_text()):
                self.items[k] = v
        except Exception:
            pass
        self.dirty = False

    def put(self, tool_ids, blocks):
        if not blocks or not tool_ids:
            return
        for tid in tool_ids:
            self.items[tid] = blocks
            self.items.move_to_end(tid)
        while len(self.items) > self.LIMIT:
            self.items.popitem(last=False)
        self.dirty = True

    def get(self, tool_id):
        return self.items.get(tool_id)

    def flush(self):
        if self.dirty:
            tmp = THINKING_FILE.with_suffix(".tmp")
            tmp.write_text(json.dumps(list(self.items.items())))
            tmp.replace(THINKING_FILE)
            self.dirty = False


stats = Stats()
thinking = ThinkingCache()


def authorized(request):
    header = request.headers.get("Authorization", "")
    if header == "Bearer " + GATEWAY_KEY or request.headers.get("x-api-key") == GATEWAY_KEY:
        return True
    sender = request.headers.get("X-Sender-Uid")
    if OWNER_UID and sender == OWNER_UID and request.headers.get("X-Sender-Anonymous") == "false":
        return True
    forwarded = request.headers.get("X-Forwarded-For")
    return forwarded is None and request.remote in ("127.0.0.1", "::1")


def error_response(status, message, kind="invalid_request_error"):
    return web.json_response({"error": {"message": message, "type": kind}}, status=status)


def offered(acct=None):
    """Models some account (or the pinned one) can serve right now."""
    pool = [acct] if acct else accounts.known()
    ready = {name for name in set(PROVIDER_OF.values()) if any(accounts.has_provider(a, name) for a in pool)}
    if not ready:                    # passes not synced yet: keep the long-standing list
        ready = {"anthropic", "openai"}
    return [m for m in MODELS if PROVIDER_OF[m["family"]] in ready]


async def models(request):
    if not authorized(request):
        return error_response(401, "Missing or wrong ManaBot gateway key.", "authentication_error")
    now = int(time.time())
    acct = request.match_info.get("acct")
    if acct in accounts.disabled():
        acct = None
    return web.json_response({"object": "list", "data": [
        {"id": m["id"], "object": "model", "created": now, "owned_by": "mana", "name": m["name"], "family": m["family"],
         "context_length": m["context"], "max_output_tokens": m["max_output"],
         "reasoning_efforts": m["efforts"], "input_modalities": ["text", "image"] if m["image"] else ["text"]}
        for m in offered(acct)]})


async def health(request):
    return web.json_response({"ok": True, "models": len(MODELS)})


async def admin_stats(request):
    if not authorized(request):
        return error_response(401, "unauthorized", "authentication_error")
    return web.json_response({**stats.data, "models_offered": [m["id"] for m in offered()]})


# ---------------- OpenAI passthrough ----------------

async def openai_chat(request, body, session):
    oa = accounts.provider("openai")
    payload = dict(body)
    payload.pop("store", None)
    if not payload.get("stream"):
        payload.pop("stream_options", None)
    # OpenAI accepts function tools with reasoning only on /v1/responses, which Mana's router does not
    # offer (it answers 404), so GPT models run tool turns without reasoning.
    if payload.get("tools"):
        payload["reasoning_effort"] = "none"
    elif payload.get("reasoning_effort") in ("minimal",):
        payload["reasoning_effort"] = "low"
    if "max_tokens" in payload and "max_completion_tokens" not in payload:
        payload["max_completion_tokens"] = payload.pop("max_tokens")
    stream = bool(payload.get("stream"))
    async with session.post(oa.url + "/chat/completions", json=payload, headers=oa.headers, allow_redirects=False) as upstream:
        if upstream.status != 200:
            text = await upstream.text()
            stats.record(body.get("model", "?"), False, error=text)
            return web.Response(status=upstream.status, text=text, content_type="application/json")
        if not stream:
            data = await upstream.json()
            usage = data.get("usage") or {}
            stats.record(body["model"], True, usage.get("prompt_tokens", 0), usage.get("completion_tokens", 0),
                         (usage.get("prompt_tokens_details") or {}).get("cached_tokens", 0))
            return web.json_response(data)
        response = web.StreamResponse(headers={"Content-Type": "text/event-stream", "Cache-Control": "no-cache"})
        await response.prepare(request)
        request["sse"] = response
        usage = {}
        buffer = b""
        async for chunk in upstream.content.iter_any():
            await response.write(chunk)
            buffer += chunk
            while b"\n" in buffer:
                line, buffer = buffer.split(b"\n", 1)
                if line.startswith(b"data: {") and b'"usage"' in line:
                    try:
                        u = json.loads(line[6:]).get("usage")
                        if u:
                            usage = u
                    except Exception:
                        pass
        stats.record(body["model"], True, usage.get("prompt_tokens", 0), usage.get("completion_tokens", 0),
                     (usage.get("prompt_tokens_details") or {}).get("cached_tokens", 0))
        await response.write_eof()
        return response


# ---------------- Anthropic translation ----------------

def text_of(content):
    if content is None:
        return ""
    if isinstance(content, str):
        return content
    return "".join(p.get("text", "") for p in content if isinstance(p, dict) and p.get("type") in ("text", "input_text"))


def image_block(part):
    url = (part.get("image_url") or {}).get("url") if isinstance(part.get("image_url"), dict) else part.get("image_url")
    if not url:
        return None
    if url.startswith("data:"):
        head, _, data = url.partition(",")
        media = head[5:].split(";")[0] or "image/png"
        return {"type": "image", "source": {"type": "base64", "media_type": media, "data": data}}
    return {"type": "image", "source": {"type": "url", "url": url}}


def user_blocks(content):
    if isinstance(content, str):
        return [{"type": "text", "text": content}] if content else []
    blocks = []
    for part in content or []:
        if not isinstance(part, dict):
            continue
        if part.get("type") in ("text", "input_text") and part.get("text"):
            blocks.append({"type": "text", "text": part["text"]})
        elif part.get("type") in ("image_url", "input_image"):
            b = image_block(part)
            if b:
                blocks.append(b)
    return blocks


def tool_result_content(content):
    if isinstance(content, str):
        return content
    blocks = user_blocks(content)
    return blocks or ""


def to_anthropic(body, model):
    system_parts = []
    messages = []

    def push(role, blocks):
        if not blocks:
            return
        if messages and messages[-1]["role"] == role:
            messages[-1]["content"].extend(blocks)
        else:
            messages.append({"role": role, "content": list(blocks)})

    for msg in body.get("messages", []):
        role = msg.get("role")
        if role in ("system", "developer"):
            t = text_of(msg.get("content"))
            if t:
                system_parts.append(t)
        elif role == "user":
            push("user", user_blocks(msg.get("content")))
        elif role == "tool":
            push("user", [{"type": "tool_result", "tool_use_id": msg.get("tool_call_id", ""),
                           "content": tool_result_content(msg.get("content"))}])
        elif role == "assistant":
            blocks = []
            calls = msg.get("tool_calls") or []
            if calls:
                cached = thinking.get(calls[0].get("id", ""))
                if cached:
                    blocks.extend(cached)
            t = text_of(msg.get("content"))
            if t:
                blocks.append({"type": "text", "text": t})
            for call in calls:
                fn = call.get("function") or {}
                try:
                    args = json.loads(fn.get("arguments") or "{}")
                    if not isinstance(args, dict):
                        args = {"value": args}
                except Exception:
                    args = {"_raw": fn.get("arguments")}
                blocks.append({"type": "tool_use", "id": call.get("id") or "toolu_" + uuid.uuid4().hex[:20],
                               "name": fn.get("name", ""), "input": args})
            push("assistant", blocks)
    if messages and messages[0]["role"] != "user":
        messages.insert(0, {"role": "user", "content": [{"type": "text", "text": "(continue)"}]})

    out = {"model": model.get("upstream", model["id"]), "messages": messages}
    max_tokens = body.get("max_completion_tokens") or body.get("max_tokens") or 32000
    out["max_tokens"] = int(min(max_tokens, model["max_output"]))
    if system_parts:
        out["system"] = [{"type": "text", "text": "\n\n".join(system_parts), "cache_control": {"type": "ephemeral"}}]
    tools = []
    for tool in body.get("tools") or []:
        fn = tool.get("function") if tool.get("type") == "function" else None
        if fn and fn.get("name"):
            tools.append({"name": fn["name"], "description": fn.get("description", ""),
                          "input_schema": fn.get("parameters") or {"type": "object", "properties": {}}})
    if tools:
        tools[-1]["cache_control"] = {"type": "ephemeral"}
        out["tools"] = tools
        choice = body.get("tool_choice")
        if choice == "required":
            out["tool_choice"] = {"type": "any"}
        elif choice == "none":
            out["tool_choice"] = {"type": "none"}
        elif isinstance(choice, dict) and (choice.get("function") or {}).get("name"):
            out["tool_choice"] = {"type": "tool", "name": choice["function"]["name"]}
        if body.get("parallel_tool_calls") is False and "tool_choice" in out and out["tool_choice"]["type"] != "none":
            out["tool_choice"]["disable_parallel_tool_use"] = True
    if messages:
        last = messages[-1]["content"]
        if last and last[-1].get("type") in ("text", "tool_result", "image"):
            last[-1]["cache_control"] = {"type": "ephemeral"}
    effort = body.get("reasoning_effort")
    if effort and effort != "none" and model["efforts"]:
        if effort == "minimal":
            effort = "low"
        if effort not in model["efforts"]:
            effort = model["efforts"][-1]
        out["thinking"] = {"type": "adaptive"}
        out["output_config"] = {"effort": effort}
    budget_thinking(out, model)
    stop = body.get("stop")
    if stop:
        out["stop_sequences"] = [stop] if isinstance(stop, str) else list(stop)[:4]
    return out


def budget_thinking(payload, model):
    """Claude 4.5 models have no adaptive thinking: turn {"type": "adaptive"} into a fixed budget below max_tokens."""
    if not model.get("budget"):
        return
    payload["model"] = model.get("upstream", model["id"])
    if (payload.get("thinking") or {}).get("type") == "adaptive":
        budget = min(10000, int(payload.get("max_tokens") or 0) - 1024)
        if budget >= 1024:
            payload["thinking"] = {"type": "enabled", "budget_tokens": budget}
        else:
            payload.pop("thinking", None)
        config = payload.get("output_config")
        if isinstance(config, dict):
            config.pop("effort", None)
            if not config:
                payload.pop("output_config", None)


def usage_of(u):
    cached = u.get("cache_read_input_tokens", 0) or 0
    written = u.get("cache_creation_input_tokens", 0) or 0
    prompt = (u.get("input_tokens", 0) or 0) + cached + written
    completion = u.get("output_tokens", 0) or 0
    return {"prompt_tokens": prompt, "completion_tokens": completion, "total_tokens": prompt + completion,
            "prompt_tokens_details": {"cached_tokens": cached}}


def openai_message(data):
    text, reasoning, calls, keep = [], [], [], []
    for b in data.get("content", []):
        if b["type"] == "text":
            text.append(b["text"])
        elif b["type"] == "thinking":
            reasoning.append(b.get("thinking", ""))
            keep.append(b)
        elif b["type"] == "redacted_thinking":
            keep.append(b)
        elif b["type"] == "tool_use":
            calls.append({"id": b["id"], "type": "function",
                          "function": {"name": b["name"], "arguments": json.dumps(b.get("input", {}))}})
    thinking.put([c["id"] for c in calls], keep)
    message = {"role": "assistant", "content": "".join(text) or None}
    if reasoning and any(reasoning):
        message["reasoning_content"] = "".join(reasoning)
    if calls:
        message["tool_calls"] = calls
    return message


async def anthropic_chat(request, body, model, session):
    an = accounts.provider("anthropic")
    payload = to_anthropic(body, model)
    stream = bool(body.get("stream"))
    if stream:
        payload["stream"] = True
    headers = {**an.headers, "anthropic-version": "2023-06-01", "content-type": "application/json"}
    created = int(time.time())
    cid = "chatcmpl-" + uuid.uuid4().hex[:24]
    async with session.post(an.url + "/v1/messages", json=payload, headers=headers, allow_redirects=False) as upstream:
        if upstream.status != 200:
            text = await upstream.text()
            stats.record(model["id"], False, error=text)
            try:
                message = json.loads(text).get("error", {}).get("message") or text
            except Exception:
                message = text
            return error_response(upstream.status, message[:2000], "upstream_error")
        if not stream:
            data = await upstream.json()
            usage = usage_of(data.get("usage") or {})
            stats.record(model["id"], True, usage["prompt_tokens"], usage["completion_tokens"], usage["prompt_tokens_details"]["cached_tokens"])
            return web.json_response({"id": cid, "object": "chat.completion", "created": created, "model": model["id"],
                                      "choices": [{"index": 0, "message": openai_message(data),
                                                   "finish_reason": STOP_REASONS.get(data.get("stop_reason"), "stop")}],
                                      "usage": usage})
        response = web.StreamResponse(headers={"Content-Type": "text/event-stream", "Cache-Control": "no-cache"})
        await response.prepare(request)
        request["sse"] = response

        async def send(delta, finish=None, usage=None):
            chunk = {"id": cid, "object": "chat.completion.chunk", "created": created, "model": model["id"],
                     "choices": [{"index": 0, "delta": delta, "finish_reason": finish}]}
            if usage is not None:
                chunk["usage"] = usage
            await response.write(b"data: " + json.dumps(chunk).encode() + b"\n\n")

        include_usage = bool((body.get("stream_options") or {}).get("include_usage"))
        await send({"role": "assistant", "content": ""})
        blocks = {}
        tool_index = {}
        raw_usage = {}
        stop = None
        buffer = b""
        event_data = []
        async for piece in upstream.content.iter_any():
            buffer += piece
            while b"\n" in buffer:
                line, buffer = buffer.split(b"\n", 1)
                line = line.rstrip(b"\r")
                if line.startswith(b"data:"):
                    event_data.append(line[5:].strip())
                    continue
                if line or not event_data:
                    continue
                try:
                    ev = json.loads(b"".join(event_data))
                except Exception:
                    event_data = []
                    continue
                event_data = []
                kind = ev.get("type")
                if kind == "message_start":
                    raw_usage.update((ev.get("message") or {}).get("usage") or {})
                elif kind == "content_block_start":
                    b = dict(ev.get("content_block") or {})
                    blocks[ev["index"]] = b
                    if b.get("type") == "tool_use":
                        i = len(tool_index)
                        tool_index[ev["index"]] = i
                        await send({"tool_calls": [{"index": i, "id": b["id"], "type": "function",
                                                    "function": {"name": b["name"], "arguments": ""}}]})
                    elif b.get("type") == "thinking":
                        b.setdefault("thinking", "")
                elif kind == "content_block_delta":
                    d = ev.get("delta") or {}
                    b = blocks.get(ev["index"], {})
                    dt = d.get("type")
                    if dt == "text_delta":
                        await send({"content": d.get("text", "")})
                    elif dt == "thinking_delta":
                        b["thinking"] = b.get("thinking", "") + d.get("thinking", "")
                        await send({"reasoning_content": d.get("thinking", "")})
                    elif dt == "signature_delta":
                        b["signature"] = b.get("signature", "") + d.get("signature", "")
                    elif dt == "input_json_delta":
                        await send({"tool_calls": [{"index": tool_index.get(ev["index"], 0),
                                                    "function": {"arguments": d.get("partial_json", "")}}]})
                elif kind == "message_delta":
                    stop = (ev.get("delta") or {}).get("stop_reason") or stop
                    raw_usage.update(ev.get("usage") or {})
                elif kind == "error":
                    err = (ev.get("error") or {}).get("message", "upstream error")
                    stats.record(model["id"], False, error=err)
                    await send({"content": ""}, "stop")
                    await response.write(b"data: " + json.dumps({"error": {"message": err, "type": "upstream_error"}}).encode() + b"\n\n")
        ordered = [blocks[i] for i in sorted(blocks)]
        keep = [b for b in ordered if b.get("type") in ("thinking", "redacted_thinking")]
        thinking.put([b["id"] for b in ordered if b.get("type") == "tool_use"], keep)
        usage = usage_of(raw_usage)
        await send({}, STOP_REASONS.get(stop, "stop"), None if include_usage else usage)
        if include_usage:
            chunk = {"id": cid, "object": "chat.completion.chunk", "created": created, "model": model["id"],
                     "choices": [], "usage": usage}
            await response.write(b"data: " + json.dumps(chunk).encode() + b"\n\n")
        await response.write(b"data: [DONE]\n\n")
        stats.record(model["id"], True, usage["prompt_tokens"], usage["completion_tokens"], usage["prompt_tokens_details"]["cached_tokens"])
        await response.write_eof()
        return response


async def end_stream_with_error(request, message, anthropic):
    """The upstream broke after the stream started: end that same stream with an error event the client understands
    (a second HTTP response on the same connection shows up as InvalidHTTPResponse in the agent)."""
    response = request.get("sse")
    try:
        if anthropic:
            ev = {"type": "error", "error": {"type": "overloaded_error", "message": message}}
            await response.write(b"event: error\ndata: " + json.dumps(ev).encode() + b"\n\n")
        else:
            await response.write(b"data: " + json.dumps({"error": {"message": message, "type": "upstream_error"}}).encode()
                                 + b"\n\ndata: [DONE]\n\n")
        await response.write_eof()
    except Exception:
        pass
    return response


# ---------------- Gemini translation ----------------

GEMINI_FINISH = {"STOP": "stop", "MAX_TOKENS": "length", "SAFETY": "content_filter", "RECITATION": "content_filter",
                 "BLOCKLIST": "content_filter", "PROHIBITED_CONTENT": "content_filter", "SPII": "content_filter",
                 "MALFORMED_FUNCTION_CALL": "stop", "OTHER": "stop"}
# Gemini 3 wants the thought signature of each function call back with it. The gateway keeps them by tool call id in
# the thinking cache; a call it does not know (older chat, other model) gets Google's documented placeholder.
GEMINI_SIG_KEY = "gemini-sig:"
GEMINI_PLACEHOLDER_SIG = "skip_thought_signature_validator"


def gemini_media(part):
    url = (part.get("image_url") or {}).get("url") if isinstance(part.get("image_url"), dict) else part.get("image_url")
    if not url:
        return None
    if url.startswith("data:"):
        head, _, data = url.partition(",")
        return {"inlineData": {"mimeType": head[5:].split(";")[0] or "image/png", "data": data}}
    ext = url.split("?")[0].rsplit(".", 1)[-1].lower()
    mime = {"png": "image/png", "gif": "image/gif", "webp": "image/webp"}.get(ext, "image/jpeg")
    return {"fileData": {"mimeType": mime, "fileUri": url}}


def gemini_user_parts(content):
    if isinstance(content, str):
        return [{"text": content}] if content else []
    parts = []
    for part in content or []:
        if not isinstance(part, dict):
            continue
        if part.get("type") in ("text", "input_text") and part.get("text"):
            parts.append({"text": part["text"]})
        elif part.get("type") in ("image_url", "input_image"):
            media = gemini_media(part)
            if media:
                parts.append(media)
    return parts


def to_gemini(body, model):
    system_parts, contents, names = [], [], {}

    def push(role, parts):
        if not parts:
            return
        if contents and contents[-1]["role"] == role:
            contents[-1]["parts"].extend(parts)
        else:
            contents.append({"role": role, "parts": list(parts)})

    for msg in body.get("messages", []):
        role = msg.get("role")
        if role in ("system", "developer"):
            t = text_of(msg.get("content"))
            if t:
                system_parts.append(t)
        elif role == "user":
            push("user", gemini_user_parts(msg.get("content")))
        elif role == "tool":
            content = msg.get("content")
            parts = gemini_user_parts(content) if not isinstance(content, str) else []
            text = content if isinstance(content, str) else "".join(p.get("text", "") for p in parts if "text" in p)
            media = [p for p in parts if "text" not in p]
            push("user", [{"functionResponse": {"name": names.get(msg.get("tool_call_id", ""), "tool"),
                                                "response": {"content": text}}}] + media)
        elif role == "assistant":
            parts = []
            t = text_of(msg.get("content"))
            if t:
                parts.append({"text": t})
            for i, call in enumerate(msg.get("tool_calls") or []):
                fn = call.get("function") or {}
                names[call.get("id", "")] = fn.get("name", "")
                try:
                    args = json.loads(fn.get("arguments") or "{}")
                    if not isinstance(args, dict):
                        args = {"value": args}
                except Exception:
                    args = {"_raw": fn.get("arguments")}
                part = {"functionCall": {"name": fn.get("name", ""), "args": args}}
                sig = thinking.get(GEMINI_SIG_KEY + call.get("id", ""))
                if sig or i == 0:
                    part["thoughtSignature"] = sig or GEMINI_PLACEHOLDER_SIG
                parts.append(part)
            push("model", parts)
    if contents and contents[0]["role"] != "user":
        contents.insert(0, {"role": "user", "parts": [{"text": "(continue)"}]})

    out = {"contents": contents}
    if system_parts:
        out["systemInstruction"] = {"parts": [{"text": "\n\n".join(system_parts)}]}
    config = {"maxOutputTokens": int(min(body.get("max_completion_tokens") or body.get("max_tokens") or model["max_output"],
                                          model["max_output"]))}
    for key, name in (("temperature", "temperature"), ("top_p", "topP")):
        if body.get(key) is not None:
            config[name] = body[key]
    stop = body.get("stop")
    if stop:
        config["stopSequences"] = [stop] if isinstance(stop, str) else list(stop)[:5]
    effort = body.get("reasoning_effort")
    level = "low" if effort in ("none", "minimal") else effort if effort in model["efforts"] else "high" if effort else None
    config["thinkingConfig"] = {"includeThoughts": True, **({"thinkingLevel": level} if level else {})}
    out["generationConfig"] = config
    decls = []
    for tool in body.get("tools") or []:
        fn = tool.get("function") if tool.get("type") == "function" else None
        if fn and fn.get("name"):
            decl = {"name": fn["name"], "description": fn.get("description", "")}
            if fn.get("parameters"):
                decl["parametersJsonSchema"] = fn["parameters"]
            decls.append(decl)
    if decls:
        out["tools"] = [{"functionDeclarations": decls}]
        choice = body.get("tool_choice")
        if choice == "required":
            out["toolConfig"] = {"functionCallingConfig": {"mode": "ANY"}}
        elif choice == "none":
            out["toolConfig"] = {"functionCallingConfig": {"mode": "NONE"}}
        elif isinstance(choice, dict) and (choice.get("function") or {}).get("name"):
            out["toolConfig"] = {"functionCallingConfig": {"mode": "ANY",
                                                           "allowedFunctionNames": [choice["function"]["name"]]}}
    return out


def gemini_usage(u):
    prompt = u.get("promptTokenCount", 0) or 0
    completion = (u.get("candidatesTokenCount", 0) or 0) + (u.get("thoughtsTokenCount", 0) or 0)
    cached = u.get("cachedContentTokenCount", 0) or 0
    return {"prompt_tokens": prompt, "completion_tokens": completion, "total_tokens": prompt + completion,
            "prompt_tokens_details": {"cached_tokens": cached}}


def gemini_deltas(data, state):
    """OpenAI deltas from one Gemini response (or stream chunk). state: tool call count, finish reason, usage."""
    deltas = []
    cand = (data.get("candidates") or [{}])[0]
    for part in (cand.get("content") or {}).get("parts") or []:
        if "functionCall" in part:
            fc = part["functionCall"]
            cid = "call_" + uuid.uuid4().hex[:24]
            if part.get("thoughtSignature"):
                thinking.put([GEMINI_SIG_KEY + cid], part["thoughtSignature"])
            deltas.append({"tool_calls": [{"index": state["tools"], "id": cid, "type": "function",
                                           "function": {"name": fc.get("name", ""),
                                                        "arguments": json.dumps(fc.get("args") or {})}}]})
            state["tools"] += 1
        elif part.get("text"):
            deltas.append({"reasoning_content": part["text"]} if part.get("thought") else {"content": part["text"]})
    if cand.get("finishReason"):
        state["finish"] = cand["finishReason"]
    if data.get("usageMetadata"):
        state["usage"] = data["usageMetadata"]
    return deltas


def gemini_finish(state):
    if state["tools"]:
        return "tool_calls"
    return GEMINI_FINISH.get(state.get("finish") or "STOP", "stop")


def gemini_error(data):
    err = data.get("error") if isinstance(data, dict) else None
    if isinstance(err, dict):
        return err.get("message") or json.dumps(err)
    if isinstance(data, dict) and data.get("detail"):
        return str(data["detail"])
    block = (data.get("promptFeedback") or {}).get("blockReason") if isinstance(data, dict) else None
    return f"Gemini blocked the prompt ({block})" if block else None


async def gemini_chat(request, body, model, session):
    ge = accounts.provider("gemini")
    payload = to_gemini(body, model)
    stream = bool(body.get("stream"))
    created = int(time.time())
    cid = "chatcmpl-" + uuid.uuid4().hex[:24]
    path = f"/models/{model['id']}:" + ("streamGenerateContent?alt=sse" if stream else "generateContent")
    headers = {**ge.headers, "content-type": "application/json"}
    state = {"tools": 0, "finish": None, "usage": {}}
    async with session.post(ge.url + path, json=payload, headers=headers, allow_redirects=False) as upstream:
        if upstream.status != 200:
            text = await upstream.text()
            stats.record(model["id"], False, error=text)
            try:
                message = gemini_error(json.loads(text)) or text
            except Exception:
                message = text
            return error_response(upstream.status, message[:2000], "upstream_error")
        if not stream:
            data = await upstream.json()
            message = {"role": "assistant", "content": None}
            for d in gemini_deltas(data, state):
                if "content" in d:
                    message["content"] = (message["content"] or "") + d["content"]
                elif "reasoning_content" in d:
                    message["reasoning_content"] = message.get("reasoning_content", "") + d["reasoning_content"]
                else:
                    message.setdefault("tool_calls", []).append({k: v for k, v in d["tool_calls"][0].items() if k != "index"})
            usage = gemini_usage(state["usage"])
            stats.record(model["id"], True, usage["prompt_tokens"], usage["completion_tokens"], usage["prompt_tokens_details"]["cached_tokens"])
            return web.json_response({"id": cid, "object": "chat.completion", "created": created, "model": model["id"],
                                      "choices": [{"index": 0, "message": message, "finish_reason": gemini_finish(state)}],
                                      "usage": usage})
        response = web.StreamResponse(headers={"Content-Type": "text/event-stream", "Cache-Control": "no-cache"})
        await response.prepare(request)
        request["sse"] = response

        async def send(delta, finish=None, usage=None):
            chunk = {"id": cid, "object": "chat.completion.chunk", "created": created, "model": model["id"],
                     "choices": [{"index": 0, "delta": delta, "finish_reason": finish}]}
            if usage is not None:
                chunk["usage"] = usage
            await response.write(b"data: " + json.dumps(chunk).encode() + b"\n\n")

        include_usage = bool((body.get("stream_options") or {}).get("include_usage"))
        await send({"role": "assistant", "content": ""})
        buffer, failed = b"", None
        async for piece in upstream.content.iter_any():
            buffer += piece
            while b"\n" in buffer:
                line, buffer = buffer.split(b"\n", 1)
                line = line.rstrip(b"\r")
                if not line.startswith(b"data:"):
                    continue
                try:
                    data = json.loads(line[5:])
                except Exception:
                    continue
                err = gemini_error(data) if not data.get("candidates") else None
                if err:
                    failed = err
                    continue
                for d in gemini_deltas(data, state):
                    await send(d)
        usage = gemini_usage(state["usage"])
        if failed:
            stats.record(model["id"], False, error=failed)
            await send({"content": ""}, "stop")
            await response.write(b"data: " + json.dumps({"error": {"message": failed, "type": "upstream_error"}}).encode() + b"\n\n")
        else:
            stats.record(model["id"], True, usage["prompt_tokens"], usage["completion_tokens"], usage["prompt_tokens_details"]["cached_tokens"])
            await send({}, gemini_finish(state), None if include_usage else usage)
        if include_usage:
            chunk = {"id": cid, "object": "chat.completion.chunk", "created": created, "model": model["id"],
                     "choices": [], "usage": usage}
            await response.write(b"data: " + json.dumps(chunk).encode() + b"\n\n")
        await response.write(b"data: [DONE]\n\n")
        await response.write_eof()
        return response


# ---------------- Anthropic Messages passthrough ----------------

def anthropic_error(status, message, kind="invalid_request_error"):
    return web.json_response({"type": "error", "error": {"type": kind, "message": message}}, status=status)


def record_messages_usage(model_id, raw):
    usage = usage_of(raw)
    stats.record(model_id, True, usage["prompt_tokens"], usage["completion_tokens"],
                 usage["prompt_tokens_details"]["cached_tokens"])


async def messages(request):
    """Anthropic Messages for Claude models, passed through to Mana's router as sent."""
    if not authorized(request):
        return anthropic_error(401, "Missing or wrong ManaBot gateway key.", "authentication_error")
    try:
        body = await request.json()
    except Exception:
        return anthropic_error(400, "The body is not JSON.")
    model_id = str(body.get("model", "")).split("/")[-1]
    model = BY_ID.get(model_id)
    if not model or model["family"] != "anthropic":
        claude = [m["id"] for m in MODELS if m["family"] == "anthropic"]
        return anthropic_error(404, f"Mana does not offer the Claude model '{model_id}'. Use one of: " + ", ".join(claude),
                               "not_found_error")
    body["model"] = model_id
    if isinstance(body.get("max_tokens"), (int, float)):
        body["max_tokens"] = int(min(body["max_tokens"], model["max_output"]))
    budget_thinking(body, model)
    an = accounts.provider("anthropic")
    headers = {**an.headers, "content-type": "application/json",
               "anthropic-version": request.headers.get("anthropic-version", "2023-06-01")}
    if request.headers.get("anthropic-beta"):
        headers["anthropic-beta"] = request.headers["anthropic-beta"]
    session = request.app["session"]
    try:
        async with session.post(an.url + "/v1/messages", json=body, headers=headers, allow_redirects=False) as upstream:
            if upstream.status != 200:
                text = await upstream.text()
                stats.record(model_id, False, error=text)
                return web.Response(status=upstream.status, text=text, content_type="application/json")
            if not body.get("stream"):
                data = await upstream.json()
                record_messages_usage(model_id, data.get("usage") or {})
                return web.json_response(data)
            response = web.StreamResponse(headers={"Content-Type": "text/event-stream", "Cache-Control": "no-cache"})
            await response.prepare(request)
            request["sse"] = response
            raw, buffer = {}, b""
            async for chunk in upstream.content.iter_any():
                await response.write(chunk)
                buffer += chunk
                while b"\n" in buffer:
                    line, buffer = buffer.split(b"\n", 1)
                    if not line.startswith(b"data:") or b'"usage"' not in line:
                        continue
                    try:
                        ev = json.loads(line[5:])
                    except Exception:
                        continue
                    if ev.get("type") == "message_start":
                        raw.update((ev.get("message") or {}).get("usage") or {})
                    elif ev.get("type") == "message_delta":
                        raw.update({k: v for k, v in (ev.get("usage") or {}).items() if v is not None})
            record_messages_usage(model_id, raw)
            await response.write_eof()
            return response
    except (asyncio.CancelledError, ConnectionResetError):
        raise
    except Exception as exc:
        stats.record(model_id, False, error=repr(exc))
        if request.get("sse") is not None and request["sse"].prepared:
            return await end_stream_with_error(request, f"The Mana model router broke off mid-answer: {exc!r}", True)
        return anthropic_error(502, f"The Mana model router failed: {exc}", "api_error")


async def chat(request):
    if not authorized(request):
        return error_response(401, "Missing or wrong ManaBot gateway key.", "authentication_error")
    try:
        body = await request.json()
    except Exception:
        return error_response(400, "The body is not JSON.")
    model_id = str(body.get("model", "")).split("/")[-1]
    model = BY_ID.get(model_id)
    if not model:
        return error_response(404, f"Mana does not offer the model '{model_id}'. Use one of: " + ", ".join(BY_ID))
    body["model"] = model_id
    session = request.app["session"]
    try:
        if model["family"] == "anthropic":
            return await anthropic_chat(request, body, model, session)
        if model["family"] == "gemini":
            return await gemini_chat(request, body, model, session)
        return await openai_chat(request, body, session)
    except (asyncio.CancelledError, ConnectionResetError):
        raise
    except Exception as exc:
        stats.record(model_id, False, error=repr(exc))
        if request.get("sse") is not None and request["sse"].prepared:
            return await end_stream_with_error(request, f"The Mana model router broke off mid-answer: {exc!r}", False)
        return error_response(502, f"The Mana model router failed: {exc}", "upstream_error")


def spread(handler):
    """Run a model handler on one Mana account: pinned by /a/<account>/..., else the first account with credits.
    An out-of-credits or missing-pass answer is retried on the next account before anything reaches the client."""
    async def run(request):
        pinned = request.match_info.get("acct")
        if pinned and pinned in accounts.disabled():     # switched off: use the spread instead
            pinned = None
        if pinned and pinned not in accounts.known():
            return error_response(404, f"No Mana account '{pinned}' here. Known: " + ", ".join(accounts.known()))
        response = None
        provider_name = None
        try:
            model_id = str((await request.json()).get("model", "")).split("/")[-1]
            family = (BY_ID.get(model_id) or {}).get("family")
            provider_name = PROVIDER_OF.get(family) if family == "gemini" else None
        except Exception:
            pass
        pool = accounts.candidates(pinned, provider_name)
        if not pool:
            return error_response(503, f"No active Mana account holds a '{provider_name}' pass yet: its helpers must "
                                       f"mint 'router:{provider_name}' (hub setting HUB_ROUTER_PROVIDERS).", "upstream_error")
        acct = pool[0]
        for acct in pool:
            for attempt in (1, 2):
                token = accounts.ACCOUNT.set(acct)
                try:
                    response = await handler(request)
                finally:
                    accounts.ACCOUNT.reset(token)
                # A short blip (e.g. Mana's proxy answering "local/private addresses" for a moment): same account
                # once more after 1 s, so it does not rest 5 minutes and the agent's turn does not die.
                if attempt == 2 or response.prepared or response.status < 400 \
                        or not accounts.transient(response.status, getattr(response, "text", None)):
                    break
                print(f"accounts: {acct} answered {response.status} (transient), retrying once", file=sys.stderr, flush=True)
                await asyncio.sleep(1)
            if pinned or response.prepared or response.status < 400:
                break
            reason = accounts.failover_reason(response.status, getattr(response, "text", None))
            if not reason:
                break
            accounts.rest(acct, reason)
        if response is not None and not response.prepared:
            response.headers["X-Mana-Account"] = acct
        return response
    return run


async def accounts_view(request):
    if not authorized(request):
        return error_response(401, "unauthorized", "authentication_error")
    return web.json_response(accounts.status())


async def flusher(app):
    async def loop():
        while True:
            await asyncio.sleep(10)
            try:
                stats.flush()
                thinking.flush()
            except Exception as exc:
                print("flush failed", exc, file=sys.stderr)
    # MANABOT_FRESH_CONNECTIONS=1 (the hub on a filtered network): no keep-alive, since idle connections die silently there.
    fresh = os.environ.get("MANABOT_FRESH_CONNECTIONS") == "1"
    app["session"] = ClientSession(timeout=ClientTimeout(total=None, sock_read=900), trust_env=True,
                                   connector=TCPConnector(force_close=True) if fresh else None)
    task = asyncio.create_task(loop())
    sync = asyncio.create_task(accounts.sync_loop(app["session"]))
    yield
    task.cancel()
    sync.cancel()
    await app["session"].close()
    stats.flush()
    thinking.flush()


def main():
    port = int(os.environ.get("MANABOT_GATEWAY_PORT") or (STATE / "port").read_text().strip())
    app = web.Application(client_max_size=64 * 1024 * 1024)
    app.cleanup_ctx.append(flusher)
    for prefix in ("", "/v1", "/a/{acct}/v1"):
        app.router.add_get(prefix + "/models", models)
        app.router.add_post(prefix + "/chat/completions", spread(chat))
        app.router.add_post(prefix + "/messages", spread(messages))
    app.router.add_get("/admin/accounts", accounts_view)
    app.router.add_get("/healthz", health)
    app.router.add_get("/admin/stats", admin_stats)
    sys.path.insert(0, str(Path(__file__).resolve().parent))
    import connections
    connections.install(app, authorized)
    web.run_app(app, host="127.0.0.1", port=port, access_log=None, print=None)


if __name__ == "__main__":
    main()
