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
    "siliconflow": {
        "label": "硅基流动",
        "base_url": "https://api.siliconflow.cn/v1",
        "model": "Qwen/Qwen3.5-35B-A3B",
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

# 抽象档位 -> 硅基流动的思维链 token 预算；on/auto 表示不设强度参数
THINKING_LEVELS = {"off": 0, "low": 512, "medium": 1024, "high": 2048, "on": -1, "auto": -1}

# 档位显示名（预算型平台可直接带 token 数，其他平台由能力表覆盖）
_THINKING_LABELS = {
    "off": "关闭（最快）",
    "low": "轻 · 512 tokens",
    "medium": "中 · 1024 tokens",
    "high": "深 · 2048 tokens",
    "on": "开启（默认强度）",
    "auto": "自动（模型默认）",
}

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
    cfg["privacy_accepted"] = bool(cfg["privacy_accepted"])
    # 思考档位按当前平台+模型收敛：从支持强度的 Qwen3 换到只支持开关的模型时，
    # 不会继续把 thinking_budget 发给不支持它的模型。
    cfg["thinking_level"] = thinking_capability(cfg)["level"]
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


# ── 思考能力适配 ──────────────────────────────────────────────────────────
# 「会不会思考」由模型决定，「怎么控制强度」是各平台自己的扩展参数。
# 这里按 base_url 域名 + 模型名归一成抽象档位 off / low / medium / high，
# 再翻译成该平台要求的字段；前端下拉的选项也由同一张表下发，避免两份清单漂移。

_EFFORT_3 = (("low", "low"), ("medium", "high"), ("high", "max"))
_EFFORT_4 = (("low", "low"), ("medium", "medium"), ("high", "high"))


def _platform(base_url):
    host = (urlparse(str(base_url or "")).netloc or "").lower()
    if "siliconflow.cn" in host or "siliconflow.com" in host:
        return "siliconflow"
    if "api.deepseek.com" in host:
        return "deepseek"
    if "dashscope.aliyuncs.com" in host:
        return "qwen"
    if "open.bigmodel.cn" in host:
        return "zhipu"
    if "api.openai.com" in host:
        return "openai"
    if "openrouter.ai" in host:
        return "openrouter"
    return "custom"


def _resolve_thinking(base_url, model):
    """返回 (mode, levels, note)：该平台+模型有哪些可选档位、实际走哪套参数。"""
    p = _platform(base_url)
    m = str(model or "").lower()

    if p == "siliconflow":
        # 硅基流动上部分模型（如 tencent/Hy4.1-flash）默认思考，且 reasoning_tokens
        # 与正文共用 max_tokens，不显式关闭会吃光预算导致 content 为空。
        # 因此 off 对全部模型统一发 enable_thinking=False，不依赖模型名白名单。
        if "qwen3" in m:
            return ("sf_budget", ["off", "low", "medium", "high"],
                    "Qwen3：enable_thinking + thinking_budget（512/1024/2048），到上限强制停思考")
        if "deepseek-v4" in m:
            return ("sf_v4", ["off", "medium", "high"],
                    "DeepSeek-V4：仅 high / max 两档；关闭用 enable_thinking=false")
        if any(h in m for h in ("glm-z1", "deepseek-r1", "qwq", "r1-distill")):
            return ("sf_budget_soft", ["off", "low", "medium", "high"],
                    "thinking_budget 为软上限，非 Qwen3 模型达到上限后可能仍继续思考")
        return ("sf_switch", ["off", "on"],
                "该模型无思考强度档位，仅支持 enable_thinking 开关；关闭可避免思考占满输出预算")

    if p == "qwen":
        if "qwen3" in m:
            return ("sf_budget", ["off", "low", "medium", "high"],
                    "Qwen3：enable_thinking + thinking_budget（512/1024/2048）")
        return ("none", ["auto"], "该模型未提供思考强度设置")

    if p == "deepseek":
        if "v4" in m:
            return ("ds_thinking", ["off", "low", "medium", "high"],
                    "DeepSeek-V4：thinking.type 开关 + reasoning_effort（low/high/max）")
        if "reasoner" in m:
            return ("ds_reasoner", ["low", "medium", "high"],
                    "推理模型常开思考，仅提供 reasoning_effort（low/high/max），不可关闭")
        return ("none", ["auto"], "该模型未提供思考强度设置")

    if p == "zhipu":
        if any(h in m for h in ("glm-5.3", "glm-5.4")):
            return ("zhipu_always", ["low", "medium", "high"],
                    "该模型常开思考，仅提供 reasoning_effort（low/high/max），不可关闭")
        if "glm-5.2" in m:
            return ("zhipu_off", ["off", "low", "medium", "high"],
                    "GLM-5.2：thinking.type 可关闭 + reasoning_effort（low/high/max）")
        if any(h in m for h in ("glm-4.5", "glm-4.6", "glm-z1", "glm-5")):
            return ("zhipu_switch", ["off", "on"],
                    "该模型仅支持 thinking.type 开/关，无强度档位")
        return ("none", ["auto"], "该模型未提供思考强度设置")

    if p == "openai":
        if "gpt-5" in m or "o1" in m or "o3" in m or "o4" in m:
            return ("openai_effort", ["off", "low", "medium", "high"],
                    "OpenAI 推理模型：reasoning_effort（none/low/medium/high）")
        return ("none", ["auto"], "该模型未提供思考强度设置")

    if p == "openrouter" and any(h in m for h in
                                 ("reasoning", "thinking", "r1", "qwen3", "gpt-5", "o1", "o3")):
        return ("openrouter_effort", ["off", "low", "medium", "high"],
                "OpenRouter 标准化 reasoning.effort（none/low/medium/high）")

    return ("none", ["auto"], "当前平台/模型未适配思考强度，不发送额外参数")


def _level_options(mode, levels):
    """把抽象档位渲染成对应平台语义的下拉文案。"""
    labels = dict(_THINKING_LABELS)
    if mode in ("sf_v4", "ds_thinking", "ds_reasoner", "zhipu_always", "zhipu_off"):
        labels.update({"low": "轻 · low", "medium": "中 · high", "high": "深 · max"})
    elif mode in ("openai_effort", "openrouter_effort", "effort_4"):
        labels.update({"low": "轻 · low", "medium": "中 · medium", "high": "高 · high"})
    return [{"value": v, "label": labels.get(v, v)} for v in levels]


def thinking_capability(cfg):
    """给设置页下发当前平台+模型可用的思考档位、说明和规范化后的当前档位。"""
    mode, levels, note = _resolve_thinking(cfg.get("base_url"), cfg.get("model"))
    level = str(cfg.get("thinking_level") or "off").strip().lower()
    if level not in levels:
        level = "off" if "off" in levels else levels[0]
    return {"mode": mode, "levels": levels, "options": _level_options(mode, levels),
            "note": note, "level": level}


def _thinking_params(cfg):
    """把抽象档位翻译成当前平台实际要发的请求参数。"""
    cap = thinking_capability(cfg)
    mode, level = cap["mode"], cap["level"]
    if mode == "none" or level in ("off", "auto"):
        if mode == "sf_switch" or mode.startswith("sf_"):
            return {"enable_thinking": False}
        if mode in ("ds_thinking", "zhipu_off", "zhipu_switch"):
            return {"thinking": {"type": "disabled"}}
        if mode == "openrouter_effort":
            return {"reasoning": {"effort": "none"}}
        if mode == "openai_effort":
            return {"reasoning_effort": "none"}
        return {}
    if mode in ("sf_budget", "sf_budget_soft"):
        return {"enable_thinking": True, "thinking_budget": THINKING_LEVELS[level]}
    if mode == "sf_v4":
        return {"enable_thinking": True,
                "reasoning_effort": "high" if level == "medium" else "max"}
    if mode == "sf_switch":
        return {}   # 开启用平台默认即可，不强行发 enable_thinking=True
    effort = dict(_EFFORT_3 if mode in ("ds_thinking", "ds_reasoner",
                                        "zhipu_always", "zhipu_off") else _EFFORT_4)
    val = effort.get(level, "medium")
    if mode in ("ds_thinking", "ds_reasoner"):
        return {"reasoning_effort": val}
    if mode in ("zhipu_always", "zhipu_off"):
        return {"reasoning_effort": val}
    if mode == "openai_effort":
        return {"reasoning_effort": val}
    if mode == "openrouter_effort":
        return {"reasoning": {"effort": val}}
    return {}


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
    if thinking_capability(cfg)["level"] not in ("off", "auto"):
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


def chat_stream(cfg, messages, cancel=None, timeout=60, max_tokens=None):
    """最终回答轮：流式 yield {"type":"delta","text":...} / {"type":"done","usage":...}。"""
    payload = {
        "model": cfg["model"],
        "messages": messages,
        "temperature": cfg["temperature"],
        "max_tokens": max_tokens or cfg["max_tokens"],
        "stream": True,
        "stream_options": {"include_usage": True},
    }
    think = _thinking_params(cfg)
    payload.update(think)
    if thinking_capability(cfg)["level"] not in ("off", "auto"):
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
