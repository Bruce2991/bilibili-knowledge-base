"""LLM 调用 / 提示词 —— 从 scripts/bilibili_knowledge_base.py 抽出（阶段 3 第 2 轮）。

本模块只写纯函数：所有需要的东西都通过参数传入，不持有任何全局/实例状态。
端点切换回调、失败原因等状态由主脚本里的薄包装方法负责读写（通过 `on_switch` /
`on_error` 回调），不要让本模块持有全局状态。

只依赖标准库；禁止 import 主脚本，避免循环依赖。
"""

import json
import os
import re
import urllib.error
import urllib.request
from typing import List, Optional


# 多端点模式下，每个端点可用的额外错误码切换集合
# 只有"额度/鉴权/网络/服务端"类错误才切换下一个端点；
# 配置类错误(404 模型名错、400 请求格式错)不切换，直接暴露给用户修。
LLM_SWITCHABLE_STATUS = frozenset({401, 402, 403, 408, 429, 500, 502, 503, 504})


def generate_correction_prompt(text: str) -> str:
    """修正语音识别错误:修复错别字、补全被截断的词、还原被误识的专有名词"""
    return f"""下面是一段B站视频的语音转录文本,由于语音识别(ASR)技术限制,原始转录存在较多错误。

请仔细阅读原文,识别并修正以下类型的错误:
1. 错别字(如 "两个钱包" 误识别为 "挽个钱包","心理资本" 误识别为 "心理质能")
2. 被截断的词语(ASR常将专有名词、术语截断)
3. 音近词错误(如 "求职" 误识别为 "求知","裁员" 误识别为 "财严")
4. 被误识的人名、地名、品牌名等专有名词
5. 缺失的标点和断句

**重要原则**:
- 只修正错误,不要改变原文语义
- 对于无法确定的词汇,保留原文并用括号标注疑似内容
- 不添加任何总结、评论或额外说明
- 保持原文的段落结构,不要重新组织内容顺序

原文:
{text}

修正后的文本:"""


def generate_organize_prompt(text: str, title: str = "") -> str:
    """结构化整理:按主题划分章节,输出内容精炼的文章"""
    instruction = (
        "你是一个专业的知识整理助手。请将下面的B站视频转录文本整理为一篇结构清晰、内容凝练的文章。\n\n"
        "【视频标题】\n"
        + title +
        "\n\n"
        "【整理要求】\n"
        "1. 根据视频内容识别核心主题和子话题,将内容划分到不同的章节/段落中(章节数量视内容而定,不要强行固定)\n"
        "2. 每个章节使用清晰的标题(如 \"## 一、[主题]\" 或 \"## 第二部分:[主题]\")\n"
        "3. 章节顺序应体现视频的逻辑结构(如:从问题提出→分析论证→结论)\n"
        "4. 在保持核心信息完整的前提下,适当精简冗余表达(如重复啰嗦的口语、语气词、无意义的感叹等)\n"
        "5. 添加适当的标点符号,使语句通顺可读\n"
        "6. 保留重要的细节、数据、举例,但删除明显的重复内容\n"
        "7. 修正明显的语音识别错误\n"
        "8. 如果原文是对话/问答/弹幕风格,可以转换为流畅的叙述风格\n"
        "9. 不要添加视频中没有的新内容,不要过度总结(如每段都写\"本章讲了XXX\"之类的废话)\n\n"
        "【输出格式】\n"
        "以 Markdown 格式输出,结构如下:\n"
        "## 一、[第一个主题]\n"
        "[整理后的内容]\n\n"
        "## 二、[第二个主题]\n"
        "[整理后的内容]\n\n"
        "(根据实际内容决定章节数量)\n\n"
        "直接输出整理后的文章,无需任何前言或后记。\n\n"
        "转录文本:\n"
        + text
    )
    return instruction


def _friendly_llm_error(status: int, message: str) -> str:
    """把 LLM 接口的报错翻成能直接照着做的说法。"""
    text = (message or "").strip()
    if status == 401:
        return f"鉴权失败(401)：llm_api_key 无效或已过期 —— {text}"
    if status == 403:
        return f"无权限(403)：该 key 未开通此模型 —— {text}"
    if status == 404:
        return f"模型不存在(404)：检查 llm_model 拼写 —— {text}"
    if status == 429:
        if "用量" in text or "quota" in text.lower() or "Token Plan" in text:
            return f"额度用尽(429)：套餐/积分已用完，需充值或换 key —— {text}"
        return f"被限流(429)：请求过快，稍后重试或降低并发 —— {text}"
    if status >= 500:
        return f"服务端错误({status})：稍后重试 —— {text}"
    return f"HTTP {status}：{text}"


def build_llm_endpoints(config: dict) -> list:
    """按优先级构造 LLM 端点列表。兼容旧的单端点配置。

    每个端点为 dict: {name, api_base, model, api_key}。
    - 配置了 llm_endpoints 时按声明顺序返回（跳过 key 为空的端点）；
    - 未配置或全部无 key 时回退到旧的 llm_* / openai_* 单端点逻辑。
    """
    endpoints = []
    raw = config.get("llm_endpoints") or []
    for ep in raw:
        if not isinstance(ep, dict):
            continue
        name = str(ep.get("name") or "endpoint")
        api_base = str(ep.get("api_base") or "").strip()
        model = str(ep.get("model") or "").strip()
        api_key = str(ep.get("api_key") or "").strip()
        # api_key_env: 从环境变量读 key，避免密钥写进配置文件
        env_name = str(ep.get("api_key_env") or "").strip()
        if env_name:
            api_key = os.environ.get(env_name, "").strip() or api_key
        if not (api_base and model and api_key):
            print(f"[LLM端点跳过] {name}: 缺少 api_base/model/api_key"
                  + (f"（已尝试环境变量 {env_name}）" if env_name else ""))
            continue
        endpoints.append({"name": name, "api_base": api_base,
                          "model": model, "api_key": api_key})

    if endpoints:
        return endpoints

    # 回退：旧的单端点配置
    api_key = config.get("llm_api_key") or config.get("openai_api_key")
    if not api_key:
        return []
    return [{
        "name": str(config.get("llm_provider") or "default"),
        "api_base": str(config.get("llm_api_base") or ""),
        "model": str(config.get("llm_model") or ""),
        "api_key": api_key,
    }]


def call_llm_once(config: dict, endpoint: dict, prompt: str):
    """调用单个端点。返回 (output, err_msg, switchable)。
    output 非空 = 成功；否则 err_msg 为原因，switchable 表示是否该切换端点。
    """
    name = endpoint["name"]
    model = endpoint["model"]
    request_data = {
        "model": model,
        "messages": [{"role": "user", "content": prompt}]
    }
    req = urllib.request.Request(
        f"{endpoint['api_base'].rstrip('/')}/chat/completions",
        data=json.dumps(request_data).encode("utf-8"),
        headers={
            "Content-Type": "application/json",
            "Authorization": f"Bearer {endpoint['api_key']}"
        },
        method="POST"
    )
    try:
        with urllib.request.urlopen(req, timeout=120) as resp:
            resp_data = json.loads(resp.read().decode("utf-8"))
        output = resp_data["choices"][0]["message"]["content"]
        # 过滤 LLM 思考标签,避免干扰下一步处理
        output = re.sub(r'<think>[\s\S]*?</think>', '', output)
        output = re.sub(r'<think>[\s\S]*?</think>', '', output)
        print(f"LLM调用成功 ({name}/{model})")
        return output.strip(), "", False

    except urllib.error.HTTPError as e:
        try:
            err_body = json.loads(e.read().decode("utf-8"))
            msg = err_body.get("error", {}).get("message", str(e))
        except Exception:
            msg = str(e)
        friendly = _friendly_llm_error(e.code, msg)
        # 额度/鉴权/服务端错误才切换；404 模型名错、400 请求格式错属于配置问题，不切
        switchable = e.code in LLM_SWITCHABLE_STATUS
        return None, f"{name}: {friendly}", switchable

    except (urllib.error.URLError, TimeoutError, ConnectionError, OSError) as e:
        # 网络层：DNS/连接失败/超时/断连，一律切换
        return None, f"{name}: 网络错误({type(e).__name__}): {e}", True

    except Exception as e:
        # 未知异常（如响应 JSON 结构异常）：保守起见不切换，直接暴露
        return None, f"{name}: {type(e).__name__}: {e}", False


def call_llm(config: dict, prompt: str, *, on_switch=None, on_error=None) -> Optional[str]:
    """统一的 LLM 调用（支持多端点按优先级 fallback）。

    失败原因通过 `on_error(msg)` 回调传出，供主脚本的薄包装方法写回
    `self.last_llm_error`（流水线据此写进步骤详情 —— "额度用尽"和"模型名写错"
    的处理办法完全不同，不能都只报一句"总结失败"）。

    切换策略：仅当端点返回额度(429/402)、鉴权(401/403)、限流(408)、
    服务端(5xx) 或网络层错误时，才尝试下一个端点；配置类错误(404/400/
    响应结构异常)直接失败并暴露，避免掩盖模型名/接口配置问题。
    """
    def _fail(msg: str) -> None:
        if on_error is not None:
            on_error(msg)

    if not config["use_external_llm"]:
        _fail(
            "use_external_llm=false：填了 llm_api_key 但总结开关没打开，"
            "把 config.yaml 的 use_external_llm 改成 true"
        )
        return None

    endpoints = build_llm_endpoints(config)
    if not endpoints:
        msg = "use_external_llm=true 但未配置任何可用端点（llm_endpoints / llm_api_key 均为空）"
        _fail(msg)
        print(msg)
        return None

    failures = []
    for idx, endpoint in enumerate(endpoints):
        output, err_msg, switchable = call_llm_once(config, endpoint, prompt)
        if output is not None:
            return output
        failures.append(err_msg)
        if not switchable:
            break
        if idx < len(endpoints) - 1:
            print(f"[LLMfallback] {err_msg} → 切换下一个端点: {endpoints[idx+1]['name']}")
            if on_switch is not None:
                on_switch(endpoints[idx + 1])

    last = "；".join(failures)
    _fail(last)
    print(f"所有 LLM 端点均失败: {last}")
    return None
