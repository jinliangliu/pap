# tests/unit/test_knowledge_parent_profile_collection.py
"""父子分块、文档画像、按集合配置三件事的边界。

三者的共同点：**失败或缺失都不能让入库/检索变成另一个结果**。
- 父块缺失 → 回落到子块，不能返回空；
- 画像失败 → 按无画像入库，不能阻断；
- 集合未配置 → 用默认参数，不能报错。
"""

from __future__ import annotations

from app.knowledge import collections, ingest, profile
from app.knowledge.retriever import KnowledgeRetriever


# ---------------------------------------------------------------- 父子分块


def _body() -> str:
    return (
        "# 一、启动前检查\n"
        + "确认电源与气源正常，检查调压器外观。\n" * 60
        + "# 二、运行维护\n"
        + "每季度清洗过滤器，每年校验压力表。\n" * 60
    )


def test_parent_groups_children_of_same_section() -> None:
    sections = ingest.split_document(_body())

    assert len(sections) > 2, "样本应该被切成多个子块"
    parents = {item.parent_index for item in sections}
    # 两节 → 至少两个父块；若父块永远只有一个子块，说明归组键取错了
    assert len(parents) >= 2
    first = [item for item in sections if item.parent_index == 0]
    assert len(first) > 1, "同一节应有多片子块共享一个父块"
    assert all(item.parent_text == first[0].parent_text for item in first)
    # 父块必须覆盖全部子块文本，不能只留最后一段
    for item in first:
        assert item.text in item.parent_text


def test_parent_disabled_returns_children_unchanged() -> None:
    sections = ingest.split_document(_body(), parent_size=0)

    assert all(item.parent_index == 0 and item.parent_text == "" for item in sections)


def test_parent_does_not_cross_sections() -> None:
    sections = ingest.split_document(_body())
    by_parent: dict[int, set[str]] = {}
    for item in sections:
        by_parent.setdefault(item.parent_index, set()).add(item.group)

    # 一个父块里出现两个不同的节标题 = 跨节拼接，读起来是「A 开头 B 结尾」
    assert all(len(groups) == 1 for groups in by_parent.values())


# ---------------------------------------------------------------- 检索回父块


def _record(index: int, text: str, parent_index: int, parent_text: str) -> dict:
    return {
        "chunk_id": f"doc-{index:04d}",
        "document_id": "doc",
        "chunk_index": index,
        "text": text,
        "title": "调压箱维护规程",
        "section": f"第 {index + 1} 段",
        "source_path": "a.md",
        "updated_at": "2026-01-01",
        "access_scope": "internal",
        "visibility": "tenant_shared",
        "allowed_roles": [],
        "owner_user_id": None,
        "document_type": "knowledge_document",
        "tags": [],
        "parent_index": parent_index,
        "parent_text": parent_text,
        "profile": {},
        "collection": None,
    }


def test_retrieval_returns_parent_text_and_dedupes() -> None:
    records = [
        _record(0, "调压箱每季度维护一次", 0, "调压箱每季度维护一次。维护前先关闭进气阀。"),
        _record(1, "维护前先关闭进气阀", 0, "调压箱每季度维护一次。维护前先关闭进气阀。"),
        _record(2, "无关内容", 1, "另一段无关内容"),
    ]
    retriever = KnowledgeRetriever(records)

    documents, _ = retriever.search(query="调压箱维护", allowed_scopes={"internal"}, top_k=5)

    # 两个父块各留一条；同一父块（0）下的两片不能重复出现
    parents = [item["parent_index"] for item in documents]
    assert len(parents) == len(set(parents)), "同一父块不应返回多条"
    hit = next(item for item in documents if item["parent_index"] == 0)
    assert "关闭进气阀" in hit["text"]
    assert hit["child_text"]


def test_retrieval_falls_back_to_child_when_no_parent() -> None:
    records = [_record(0, "调压箱每季度维护一次", 0, "")]
    retriever = KnowledgeRetriever(records)

    documents, _ = retriever.search(query="调压箱维护", allowed_scopes={"internal"}, top_k=3)

    assert len(documents) == 1
    assert documents[0]["text"] == "调压箱每季度维护一次"


# ---------------------------------------------------------------- 文档画像


def test_profile_normalize_rejects_unknown_doc_type() -> None:
    out = profile._normalize({  # noqa: SLF001
        "gist": "规定调压箱维护周期",
        "topics": ["调压箱", "维护"],
        "doc_type": "技术标准",  # 不在枚举里
        "typical_question": "调压箱多久维护一次？",
    })
    assert out is not None
    assert out["doc_type"] == "其他"


def test_profile_normalize_drops_empty_payload() -> None:
    assert profile._normalize({}) == {}


def test_profile_extract_json_tolerates_fence() -> None:
    raw = '```json\n{"gist":"x","topics":[],"doc_type":"其他","typical_question":""}\n```'
    assert profile._extract_json(raw)["gist"] == "x"  # noqa: SLF001


async def test_profile_returns_none_without_model(monkeypatch) -> None:
    """模型没配时必须静默返回 None，而不是把入库拖挂。"""

    async def _no_model():
        raise RuntimeError("not configured")

    monkeypatch.setattr(
        "app.services.model_service.resolve_text_model", _no_model, raising=False
    )
    assert await profile.generate_profile(title="x", body="正文") is None


# ---------------------------------------------------------------- 集合配置


def test_config_for_falls_back_to_default() -> None:
    assert collections.config_for({}, None) is collections.DEFAULT
    assert collections.config_for({}, "标准").chunk_size == ingest.CHUNK_SIZE


def test_config_for_uses_registered_collection() -> None:
    cfg = collections.CollectionConfig(name="工单", chunk_size=200, parent_chunk_size=0)
    assert collections.config_for({"工单": cfg}, "工单").chunk_size == 200
    assert collections.config_for({"工单": cfg}, "工单").effective_parent_size == 0
