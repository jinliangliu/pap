# tests/unit/test_clarify_resolution.py
"""追问不要问第二遍。

2026-12-09 的生产事故：构建助手问「这份 prompt 是给谁用的」，给出四个选项，
其中 `value` 就包含 `design_doc`。用户连答 `design_doc`、`both`——**都命中选项**——
系统一次都没接住，连问六轮，话题被卡死。

根因不在模型，在状态：追问轮不保存锚点，下一轮 `planned_*` 被清空，
模型每轮从零理解需求，field 名一路漂移（purpose → target → prompt_target）。

这里守四件事：
1. 命中选项的判定要认 value、认中文 label、认「整句包含」；
2. 多命中不猜——猜错比多问一次贵；
3. 锚点跨轮保留，且只在上一轮确实是追问时保留；
4. 锚点与命中结果必须真的送到规划器手里。
"""

from __future__ import annotations

import json

from langchain_core.messages import HumanMessage

from app.agents import clarify, nodes
from app.agents import planner as planner_module
from app.agents.schemas import ActionPlan

ITEMS = [
    {
        "question": "这份 prompt 是要做什么用的？",
        "field": "purpose",
        "options": [
            {"label": "给某个智能体写系统提示词", "value": "agent_instruction"},
            {"label": "写一份产品/设计文档，讲清小机器人的设计思路", "value": "design_doc"},
        ],
    }
]


# ---------------------------------------------------------------- 匹配


def test_matches_value_exactly():
    """用户打的是 value，这是事故里的实际输入。"""
    hit = clarify.resolve_answer("design_doc", ITEMS)

    assert hit is not None
    assert hit["value"] == "design_doc"
    assert hit["field"] == "purpose"


def test_matches_label_exactly():
    hit = clarify.resolve_answer("给某个智能体写系统提示词", ITEMS)

    assert hit is not None
    assert hit["value"] == "agent_instruction"


def test_matches_inside_a_sentence():
    """用户不会照着按钮打字，会写一整句。"""
    hit = clarify.resolve_answer("我要一份设计文档，讲清思路", ITEMS)

    assert hit is not None
    assert hit["value"] == "design_doc"


def test_ignores_punctuation_and_case():
    assert clarify.resolve_answer("Design_Doc。", ITEMS) is not None


def test_ambiguous_match_is_refused():
    """一句话命中两个选项时不猜：猜错会把任务带到用户没选的方向。"""
    items = [
        {
            "question": "选哪个",
            "field": "x",
            "options": [
                {"label": "设计文档", "value": "a"},
                {"label": "设计文档补充", "value": "b"},
            ],
        }
    ]

    assert clarify.resolve_answer("设计文档补充一下", items) is None


def test_no_match_returns_none():
    assert clarify.resolve_answer("随便", ITEMS) is None
    assert clarify.resolve_answer("", ITEMS) is None


# ---------------------------------------------------------------- 锚点跨轮


def _state(**over):
    base = {
        "intent": "clarify",
        "pending_clarify": {"question": "问什么", "items": ITEMS, "rounds": 1},
        "clarify_rounds": 1,
        "messages": [HumanMessage(content="design_doc")],
        "tool_observations": [],
        "tool_steps": 0,
        "final_response": "问什么",
    }
    base.update(over)
    return base


async def test_anchor_survives_only_after_a_clarify_turn():
    kept = await nodes.begin_turn(_state())
    assert kept["pending_clarify"] is not None
    assert kept["clarify_answer"]["value"] == "design_doc"

    # 上一轮不是追问：旧锚点必须清掉，否则若干轮后一句无关的话会被它接走
    dropped = await nodes.begin_turn(_state(intent="chat"))
    assert dropped["pending_clarify"] is None
    assert dropped["clarify_rounds"] == 0
    assert dropped["clarify_answer"] is None


async def test_anchor_kept_but_answer_empty_when_unmatched():
    kept = await nodes.begin_turn(
        _state(messages=[HumanMessage(content="说不好")])
    )

    assert kept["pending_clarify"] is not None
    assert kept["clarify_answer"] is None


# ---------------------------------------------------------------- 送进规划器


class _Recorder:
    def __init__(self) -> None:
        self.payload: dict | None = None

    async def ainvoke(self, messages):  # noqa: ANN001
        self.payload = json.loads(messages[-1][1])
        return ActionPlan(action="chat", response="好")


async def test_payload_carries_anchor_and_answer(monkeypatch):
    recorder = _Recorder()
    planner_module.set_planner_for_tests(recorder)
    try:
        await planner_module.create_action_plan(
            user_message="design_doc",
            available_tools=[],
            pending_clarify=_state()["pending_clarify"],
            clarify_answer={"question": "问什么", "field": "purpose", "label": "设计文档", "value": "design_doc"},
            clarify_rounds=1,
        )
    finally:
        planner_module.set_planner_for_tests(None)

    assert recorder.payload is not None
    assert recorder.payload["clarify_answer"]["value"] == "design_doc"
    assert recorder.payload["clarify_rounds"] == 1
    assert recorder.payload["pending_clarify"]["question"] == "问什么"


async def test_payload_omits_anchor_on_a_fresh_turn():
    """没有追问时不放空壳字段，免得模型以为系统在催它提问。"""
    recorder = _Recorder()
    planner_module.set_planner_for_tests(recorder)
    try:
        await planner_module.create_action_plan(
            user_message="新建一个智能体",
            available_tools=[],
        )
    finally:
        planner_module.set_planner_for_tests(None)

    assert recorder.payload is not None
    assert "pending_clarify" not in recorder.payload
    assert "clarify_answer" not in recorder.payload


# ---------------------------------------------------------------- 降级文案


def test_describe_options_lists_choices_for_copying():
    text = clarify.describe_options(_state()["pending_clarify"])

    assert "1." in text and "2." in text
    assert "给某个智能体写系统提示词" in text
    assert "编号" in text


def test_describe_pending_says_answered():
    text = clarify.describe_pending(
        _state()["pending_clarify"],
        {"label": "设计文档", "value": "design_doc", "field": "purpose"},
    )

    assert "不要再问一遍" in text
    assert "design_doc" in text


# ---------------------------------------------------------------- 同类问题判定


def test_same_question_detected():
    """换个说法问同一件事，也算同一个问题。"""
    assert clarify.looks_same_question(
        "这份 prompt 是给谁用的？", "这份 prompt 的用途是什么？"
    )
    assert clarify.looks_same_question("问什么", "问什么")


def test_different_question_not_flagged():
    """模型接住答案后换了个新问题，不该被降级惩罚。"""
    assert not clarify.looks_same_question(
        "fc_ 前缀的工具要删哪些？", "新工具的 Bearer 凭据怎么给？"
    )


# ---------------------------------------------------------------- 轮次推进


def _item(field, *values):
    return {
        "field": field,
        "options": [{"label": v, "value": v} for v in values],
    }


def test_answered_field_moves_on():
    """答了 name，接着问 kind：进展，计数归零。"""
    repeated, rounds = clarify.advance(
        answer={"field": "name", "label": "PartKeeper", "value": "partkeeper"},
        items=[_item("kind", "mcp", "http")],
        question="连接器类型是哪种？",
        previous_question="这个连接器接的是哪个外部系统？",
        current_rounds=1,
    )

    assert repeated is False
    assert rounds == 0


def test_same_field_asked_again_is_repeated():
    """答了 name，又问 name：这就是死循环本体。"""
    repeated, _ = clarify.advance(
        answer={"field": "name", "label": "PartKeeper", "value": "partkeeper"},
        items=[_item("name", "partkeeper", "fiocloud")],
        question="这个连接器接的是哪个外部系统？",
        previous_question="这个连接器接的是哪个外部系统？",
        current_rounds=1,
    )

    assert repeated is True


def test_unanswered_round_accumulates():
    """用户没答上任何选项，追问继续，计数累加。"""
    repeated, rounds = clarify.advance(
        answer=None,
        items=[_item("kind", "mcp", "http")],
        question="类型是哪种？",
        previous_question="接哪个系统？",
        current_rounds=1,
    )

    assert repeated is False
    assert rounds == 2


def test_text_only_question_falls_back_to_similarity():
    """两边都没有字段时，用句子相似度兜底。"""
    repeated, _ = clarify.advance(
        answer={"field": None, "label": "设计文档", "value": "design_doc"},
        items=[{"question": "这份 prompt 是给谁用的？", "options": []}],
        question="这份 prompt 的用途是什么？",
        previous_question="这份 prompt 是给谁用的？",
        current_rounds=1,
    )

    assert repeated is True

    moved_on, _ = clarify.advance(
        answer={"field": None, "label": "设计文档", "value": "design_doc"},
        items=[{"question": "要写多长？", "options": []}],
        question="要写多长？",
        previous_question="这份 prompt 是给谁用的？",
        current_rounds=1,
    )

    assert moved_on is False
