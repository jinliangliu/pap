# app/knowledge/profile.py
"""文档画像：入库时一次 LLM 调用，产出可检索的「这份文档讲什么」。

## 为什么值得多花这一次调用

检索层能拿到全文，但拿不到「这份文档是什么」。三处会因此变差：

1. **检索路由**：问「调压箱多久维护一次」时，一份《维护规程》与一份
   《产品选型手册》可能都命中「维护」；画像里的 `doc_type` 能把前者排前面。
2. **答复开场**：模型看到的是若干 512 字片段，不知道它们来自一份标准还是一份
   工单记录，容易把「建议」写成「规定」。
3. **缺口判断**：`probe_knowledge_gaps.py` 现在只能看命中率；有
   `typical_question` 才能判断「这份资料本来该回答什么、现在答不上来」。

## 失败必须 fail-open

画像不是检索的前提。模型超时、返回非 JSON、配置缺失，一律返回 None，
入库照常完成——把「画像失败」升级成「文档入库失败」是拿主流程给辅助信息陪葬。
调用方按 `documents.metadata_json.profile` 是否为空判断，不要假设它一定在。
"""

from __future__ import annotations

import json
import logging
import re
from typing import Any

logger = logging.getLogger(__name__)

# 送进模型的正文上限。画像要的是「这份文档讲什么」，不是逐字摘要；
# 8000 字足够覆盖标题、目录与开头几节，也避免把一次入库变成一次长上下文计费。
_MAX_INPUT_CHARS = 8000
_TIMEOUT_SECONDS = 20.0

_DOC_TYPES = ("标准规范", "操作手册", "工单记录", "技术方案", "培训材料", "制度文件", "其他")

_PROMPT = """你在为一份资料建立索引卡片。只输出 JSON，不要解释，不要 Markdown 代码块。

字段要求：
- gist：一句话说明这份文档解决什么问题，40 字以内，不要复述标题。
- topics：3–6 个主题词，每个 2–8 字，用于检索路由。
- doc_type：从 {doc_types} 中选一个最贴近的。
- typical_question：这份文档最可能被用来回答的一个具体问题，25 字以内。

约束：
- 只依据正文判断，不要补充正文没有的内容。
- 拿不准的字段留空字符串或空数组，不要编。

标题：{title}

正文（节选）：
{body}

输出示例：{{"gist":"...","topics":["...","..."],"doc_type":"标准规范","typical_question":"..."}}"""


def _extract_json(raw: str) -> dict[str, Any] | None:
    """从模型输出里取 JSON。容忍代码块与前后废话，取不到就 None。"""
    text = (raw or "").strip()
    if not text:
        return None

    fenced = re.search(r"```(?:json)?\s*(\{.*?\})\s*```", text, re.S)
    if fenced:
        text = fenced.group(1)
    else:
        start, end = text.find("{"), text.rfind("}")
        if start >= 0 and end > start:
            text = text[start : end + 1]

    try:
        payload = json.loads(text)
    except ValueError:
        return None
    return payload if isinstance(payload, dict) else None


def _normalize(payload: dict[str, Any]) -> dict[str, Any]:
    """把模型输出收成固定形状。缺字段给空值，多余字段丢掉。"""
    gist = str(payload.get("gist") or "").strip()[:120]
    doc_type = str(payload.get("doc_type") or "").strip()
    if doc_type not in _DOC_TYPES:
        # 模型爱自创类型（「技术标准」「行业规范」）。不在枚举里就退回「其他」，
        # 不要把这个字段变成自由文本——检索路由要靠它分组。
        doc_type = "其他"

    topics_raw = payload.get("topics") or []
    topics: list[str] = []
    if isinstance(topics_raw, list):
        for item in topics_raw:
            word = str(item or "").strip()
            if word and word not in topics and len(word) <= 20:
                topics.append(word)
    topics = topics[:6]

    question = str(payload.get("typical_question") or "").strip()[:80]

    if not gist and not topics and not question:
        return {}

    return {
        "gist": gist,
        "topics": topics,
        "doc_type": doc_type,
        "typical_question": question,
    }


async def generate_profile(
    *,
    title: str,
    body: str,
    timeout: float = _TIMEOUT_SECONDS,
) -> dict[str, Any] | None:
    """生成文档画像。任何失败都返回 None，绝不抛给入库流程。"""
    text = (body or "").strip()
    if not text:
        return None

    # 局部导入：入库脚本可能在没配模型的环境里跑（离线重建、CI）。
    # 这种时候不该先 import 整套模型服务再失败。
    try:
        from dataclasses import replace

        from app.services.model_service import build_chat_model, resolve_text_model

        config = await resolve_text_model()
        if not getattr(config, "configured", False):
            return None

        model = build_chat_model(
            replace(config, temperature=0.0, reasoning_mode="auto"),
            temperature=0.0,
            timeout=int(timeout),
            max_retries=0,
        )
    except Exception:  # noqa: BLE001 - 模型没配等于没有画像，不是错误
        logger.debug("画像生成跳过：模型不可用。", exc_info=True)
        return None

    prompt = _PROMPT.format(
        doc_types="、".join(_DOC_TYPES),
        title=(title or "")[:200],
        body=text[:_MAX_INPUT_CHARS],
    )

    from langchain_core.messages import HumanMessage

    try:
        response = await model.ainvoke([HumanMessage(content=prompt)])
        raw = getattr(response, "content", "")
        if isinstance(raw, list):
            raw = "".join(str(part) for part in raw)
    except Exception:  # noqa: BLE001 - 超时/限流/网络，都不影响入库
        logger.info("画像生成失败，按无画像入库。", exc_info=True)
        return None

    payload = _extract_json(str(raw))
    if payload is None:
        logger.info("画像输出不是合法 JSON，按无画像入库。")
        return None

    return _normalize(payload) or None
