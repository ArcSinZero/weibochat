# -*- coding: utf-8 -*-
"""OpenAI 兼容 Chat Completions 客户端（BYOK，零新依赖）。

只为右侧 AI 分析服务：
- 统一各服务商的 base_url / model / tools / 流式 SSE；
- 把 HTTP 与网络异常归一成中文可读的 LLMError，密钥永不进错误信息；
- 连接测试时探测模型是否支持 tools（function calling），不支持则明确提示换模型。
"""

import json
from urllib.parse import urlparse

import requests

# 预设只填 base_url 与默认模型；api_key 由用户自填（DPAPI 加密存放）
PROVIDERS = {
    "deepseek": {
        "label": "DeepSeek（推荐）",
        "base_url": "https://api.deepseek.com/v1",
        "model": "deepseek-chat",
    },
    "qwen": {
        "label": "通义千问",
        "base_url": "https://dashscope.aliyuncs.com/compatible-mode/v1",
        "model": "qwen-plus",
    },
    "kimi": {
        "label": "Kimi",
        "base_url": "https://api.moonshot.cn/v1",
        "model": "moonshot-v1-8k",
    },
    "openai": {
        "label": "OpenAI",
        "base_url": "https://api.openai.com/v1",
        "model": "gpt-4o-mini",
    },
    "openrouter": {
        "label": "OpenRouter",
        "base_url": "https://openrouter.ai/api/v1",
        "model": "deepseek/deepseek-chat",
    },
    "custom": {
        "label": "自定义（OpenAI 兼容）",
        "base_url": "",
        "model": "",
    },
}

DEFAULT_CONFIG = {
    "provider": "deepseek",
    "base_url": PROVIDERS["deepseek"]["base_url"],
    "api_key": "",
    "model": PROVIDERS["deepseek"]["model"],
    "temperature": 0.3,
    "max_tokens": 1200,
    "max_messages_per_ask": 500,
    "max_context_chars": 24000,
    "max_steps": 10,
    "max_calls_per_min": 10,
    "thinking_level": "off",
    "privacy_accepted": False,
}

# 思考强度 -> 最大思维链 token 数（仅硅基流动等支持 enable_thinking 的模型生效）
THINKING_LEVELS = {"off": 0, "low": 512, "medium": 1024, "high": 2048}

MESSAGES = {
    "AUTH_FAILED": "API Key 无效或没有权限，请到设置里检查密钥",
    "RATE_LIMIT": "服务商限流，请稍后再试",
    "QUOTA_EXCEEDED": "账户余额不足或额度已用完",
    "MODEL_NOT_FOUND": "模型不存在，请到设置里核对模型名",
    "UNSUPPORTED_TOOLS": "当前模型不支持工具调用，请换用 DeepSeek / qwen-plus 等支持 tools 的模型",
    "TIMEOUT": "请求模型超时，请稍后重试",
    "NETWORK": "无法连接模型服务，请检查网络或 base_url",
    "BAD_CONFIG": "AI 配置不完整，请到设置里填写 API Key 与服务地址",
    "API_ERROR": "模型服务返回错误",
    "CANCELLED": "已停止本次分析",
    "NO_TOOL": "模型未调用工具读取聊天记录，无法基于真实数据回答",
}


class LLMError(Exception):
    def __init__(self, code, message=None, detail=""):
        self.code = code
        self.message = message or MESSAGES.get(code, code)
        self.detail = (detail or "")[:200]
        super().__init__(self.message)


def normalize_config(raw):
    """把用户配置补齐默认值并做边界校验；返回新字典。"""
    cfg = dict(DEFAULT_CONFIG)
    for k, v in (raw or {}).items():
        if k in cfg and v is not None:
            cfg[k] = v
    cfg["provider"] = str(cfg["provider"] or "custom")
    cfg["base_url"] = str(cfg["base_url"] or "").strip().rstrip("/")
    cfg["api_key"] = str(cfg["api_key"] or "").strip()
    cfg["model"] = str(cfg["model"] or "").strip()
    for key, lo, hi in (("temperature", 0.0, 1.0), ("max_tokens", 128, 4096),
                        ("max_messages_per_ask", 20, 500),
                        ("max_context_chars", 4000, 60000),
                        ("max_steps", 1, 12), ("max_calls_per_min", 1, 60)):
        try:
            cfg[key] = max(lo, min(hi, float(cfg[key]) if key == "temperature" else int(cfg[key])))
        except (TypeError, ValueError):
            cfg[key] = DEFAULT_CONFIG[key]
    cfg["thinking_level"] = str(cfg["thinking_level"] or "off").strip().lower()
    if cfg["thinking_level"] not in THINKING_LEVELS:
        cfg["thinking_level"] = "off"
    cfg["privacy_accepted"] = bool(cfg["privacy_accepted"])
    return cfg


def is_configured(cfg):
    p = urlparse(cfg["base_url"])
    return bool(cfg["api_key"] and cfg["model"] and p.scheme in ("http", "https") and p.netloc)


def _error_from_response(resp):
    status = resp.status_code
    detail = ""
    try:
        obj = resp.json()
        detail = str((obj.get("error") or {}).get("message") or obj.get("message") or "")
    except Exception:
        detail = (resp.text or "")[:200]
    low = (detail or "").lower()
    if status in (401, 403):
        return LLMError("AUTH_FAILED", detail=detail)
    if status == 429:
        return LLMError("RATE_LIMIT", detail=detail)
    if status == 402 or "insufficient" in low or "balance" in low:
        return LLMError("QUOTA_EXCEEDED", detail=detail)
    if status == 404:
        return LLMError("MODEL_NOT_FOUND", detail=detail)
    if status == 400 and any(w in low for w in ("tool", "function_call")):
        return LLMError("UNSUPPORTED_TOOLS", detail=detail)
    return LLMError("API_ERROR", detail=detail)


# 硅基流动上这些模型默认开启「思考模式」，会先输出大段 reasoning_content，
# 容易拖慢首轮规划、触发超时；可按 thinking_level 控制强度或关闭。
_THINKING_MODEL_HINTS = ("qwen3", "glm-z1", "deepseek-r1")


def _is_thinking_model(cfg):
    """仅对硅基流动的思考模型发送思考参数，避免误伤其他服务商。"""
    return ("siliconflow.cn" in cfg["base_url"]
            and any(h in cfg["model"].lower() for h in _THINKING_MODEL_HINTS))


def _thinking_params(cfg):
    """按配置生成思考参数；关闭时返回 enable_thinking=False，开启时带 thinking_budget。"""
    if not _is_thinking_model(cfg):
        return {}
    budget = THINKING_LEVELS.get(str(cfg.get("thinking_level") or "off"), 0)
    if budget <= 0:
        return {"enable_thinking": False}
    return {"enable_thinking": True, "thinking_budget": budget}


def _request(cfg, payload, stream=False, timeout=60):
    if not is_configured(cfg):
        raise LLMError("BAD_CONFIG")
    url = cfg["base_url"] + "/chat/completions"
    headers = {"Content-Type": "application/json",
               "Authorization": "Bearer " + cfg["api_key"]}
    try:
        return requests.post(url, json=payload, headers=headers,
                             stream=stream, timeout=(10, timeout))
    except requests.exceptions.Timeout:
        raise LLMError("TIMEOUT")
    except requests.exceptions.RequestException:
        raise LLMError("NETWORK")


def normalize_usage(raw):
    """把 OpenAI 兼容 usage 归一成 prompt/completion/total 三项整数，无有效数据返回 None。"""
    if not isinstance(raw, dict):
        return None
    out = {}
    for k in ("prompt_tokens", "completion_tokens", "total_tokens"):
        try:
            out[k] = int(raw.get(k) or 0)
        except (TypeError, ValueError):
            out[k] = 0
    if not out["total_tokens"]:
        out["total_tokens"] = out["prompt_tokens"] + out["completion_tokens"]
    return out if any(out.values()) else None


def add_usage(acc, raw):
    """把一次请求的用量累加进 acc，返回是否取到了新数据。"""
    u = normalize_usage(raw)
    if not u or not isinstance(acc, dict):
        return False
    for k, v in u.items():
        acc[k] = int(acc.get(k) or 0) + v
    return True


def chat_once(cfg, messages, tools=None, timeout=60, usage_out=None, cancel=None,
              tool_choice="auto"):
    """工具规划轮：非流式，返回 assistant message dict；用量累加进 usage_out。"""
    if cancel is not None and cancel.is_set():
        raise LLMError("CANCELLED")
    payload = {
        "model": cfg["model"],
        "messages": messages,
        "temperature": cfg["temperature"],
        "max_tokens": cfg["max_tokens"],
        "stream": False,
    }
    if tools:
        payload["tools"] = tools
        payload["tool_choice"] = tool_choice or "auto"
    think = _thinking_params(cfg)
    payload.update(think)
    if think.get("enable_thinking"):
        timeout = max(timeout, 120)
    resp = _request(cfg, payload, stream=False, timeout=timeout)
    if cancel is not None and cancel.is_set():
        resp.close()
        raise LLMError("CANCELLED")
    if resp.status_code >= 400:
        raise _error_from_response(resp)
    try:
        data = resp.json()
        msg = data["choices"][0]["message"]
    except Exception:
        raise LLMError("API_ERROR", detail="响应格式异常")
    if usage_out is not None:
        add_usage(usage_out, data.get("usage"))
    return msg


def chat_stream(cfg, messages, cancel=None, timeout=60):
    """最终回答轮：流式 yield {"type":"delta","text":...} / {"type":"done","usage":...}。"""
    payload = {
        "model": cfg["model"],
        "messages": messages,
        "temperature": cfg["temperature"],
        "max_tokens": cfg["max_tokens"],
        "stream": True,
        "stream_options": {"include_usage": True},
    }
    think = _thinking_params(cfg)
    payload.update(think)
    if think.get("enable_thinking"):
        timeout = max(timeout, 120)
    resp = _request(cfg, payload, stream=True, timeout=timeout)
    # 硅基流动的 text/event-stream 不带 charset，requests 默认按 ISO-8859-1
    # 解码，会把 UTF-8 中文变成「å¤§å®¶」这类乱码；这里强制按 UTF-8 读。
    resp.encoding = "utf-8"
    if cancel is not None and cancel.is_set():
        resp.close()
        raise LLMError("CANCELLED")
    if resp.status_code >= 400:
        err = _error_from_response(resp)
        low = (err.detail or "").lower()
        if resp.status_code == 400 and any(
                w in low for w in ("stream_options", "include_usage")):
            # 少数中转/老接口不认 stream_options，去掉后重试一次
            resp.close()
            payload.pop("stream_options", None)
            resp = _request(cfg, payload, stream=True, timeout=timeout)
            resp.encoding = "utf-8"
            if cancel is not None and cancel.is_set():
                resp.close()
                raise LLMError("CANCELLED")
        else:
            raise err
    if resp.status_code >= 400:
        raise _error_from_response(resp)
    usage = None
    try:
        for line in resp.iter_lines(decode_unicode=True):
            if cancel is not None and cancel.is_set():
                raise LLMError("CANCELLED")
            if not line:
                continue
            line = line.strip()
            if not line.startswith("data:"):
                continue
            data = line[5:].strip()
            if data == "[DONE]":
                break
            try:
                obj = json.loads(data)
            except Exception:
                continue
            if obj.get("usage"):
                usage = obj["usage"]
            choices = obj.get("choices") or []
            if not choices:
                continue
            delta = choices[0].get("delta") or {}
            reason = (delta.get("reasoning_content") or delta.get("reasoning")
                      or delta.get("thinking"))
            if reason:
                yield {"type": "reasoning", "text": reason}
            text = delta.get("content")
            if text:
                yield {"type": "delta", "text": text}
        yield {"type": "done", "usage": normalize_usage(usage)}
    finally:
        resp.close()


def test_connection(cfg):
    """测试连通性与 tools 支持；返回 (ok, message)。"""
    if not is_configured(cfg):
        return False, MESSAGES["BAD_CONFIG"]
    probe_tools = [{
        "type": "function",
        "function": {
            "name": "probe_tool",
            "description": "仅用于探测工具调用能力，不要调用",
            "parameters": {"type": "object", "properties": {}},
        },
    }]
    try:
        chat_once(cfg, [
            {"role": "system", "content": "你是一个连通性测试助手，只回复 OK。"},
            {"role": "user", "content": "回复 OK"},
        ], tools=probe_tools, timeout=20)
        return True, f"连接成功，{cfg['model']} 支持工具调用"
    except LLMError as e:
        return False, e.message
    except Exception:
        return False, MESSAGES["API_ERROR"]
