# app/agents/clarify.py
"""把模型给的分项追问收敛成界面可直接渲染的形状。

为什么要服务端再洗一遍：`clarify_items` 是**模型输出**，它会出现在控制台中
每一个用户的气泡里、并随消息落进 `messages.metadata`。模型给的条数、长度、
重复项都不受控——真出现一条 3000 字的「问题」或四十个选项，界面会被撑爆，
库里也会留一份永远没人看的长文本。

这里的取舍只有三条：

1. **只删不编**：没有候选的项不会被编出候选，只会保留成一个待填的输入框。
2. **超限就截断，不丢整项**：宁可少几个字，也不要让用户看到「有一条被吞了」。
3. **字段名只认白名单**：`field` 由模型填写，若不在本轮 `missing_fields` 里就清空。
   它是给「这条在补哪个槽」做标注的，乱填会让后续补参落到错误的字段上。
"""

from __future__ import annotations

from collections.abc import Iterable
from typing import Any

# 与 `ActionPlan.clarify_items` 的描述、system prompt 里的数字保持一致。
MAX_ITEMS = 3
MAX_OPTIONS = 6
MAX_QUESTION_CHARS = 180
MAX_LABEL_CHARS = 60
MAX_VALUE_CHARS = 400


def _text(value: Any, limit: int) -> str:
    if not isinstance(value, str):
        return ""
    return value.strip()[:limit]


def _as_dict(item: Any) -> dict[str, Any] | None:
    """统一成 dict。

    调用方既可能给 `ActionPlan` 里的 pydantic 对象，也可能给 checkpoint
    反序列化出来的 dict——两条路都得认。只认 dict 的话，pydantic 那侧的
    每一项都会被当成「非字符串」静默丢掉，界面上一张卡都没有，而正文还在说
    「请在下面选一项」。
    """
    if isinstance(item, dict):
        return item
    dump = getattr(item, "model_dump", None)
    if callable(dump):
        try:
            data = dump()
        except Exception:
            return None
        return data if isinstance(data, dict) else None
    return None


def _options(raw: Any) -> list[dict[str, str]]:
    """候选答案：去空、去重（按 label）、限量。

    去重按 label 而不是 value：界面上用户看到的是 label，两条一样的字
    点了却是两个不同答案，是没人能解释的行为。
    """
    items: Iterable[Any] = raw if isinstance(raw, list) else []
    out: list[dict[str, str]] = []
    seen: set[str] = set()

    for item in items:
        if len(out) >= MAX_OPTIONS:
            break

        data = _as_dict(item)
        if data is not None:
            label = _text(data.get("label"), MAX_LABEL_CHARS)
            value = _text(data.get("value"), MAX_VALUE_CHARS)
        else:
            # 模型偶尔把选项写成纯字符串数组，这不是错误，按 label 收下。
            label = _text(item, MAX_LABEL_CHARS)
            value = ""

        if not label or label in seen:
            continue
        seen.add(label)
        out.append({"label": label, "value": value or label})

    return out


def normalize_items(
    raw: Any,
    *,
    allowed_fields: Iterable[str] | None = None,
) -> list[dict[str, Any]]:
    """返回 `[{question, field, options: [{label, value}]}]`，空输入返回 `[]`。

    `allowed_fields` 传 `None` 表示不做字段白名单校验。
    """
    if not isinstance(raw, list):
        return []

    allowed = None if allowed_fields is None else {str(f) for f in allowed_fields}
    out: list[dict[str, Any]] = []
    seen: set[str] = set()

    for item in raw:
        if len(out) >= MAX_ITEMS:
            break

        data = _as_dict(item)
        if data is not None:
            question = _text(data.get("question"), MAX_QUESTION_CHARS)
            field = _text(data.get("field"), 64) or None
            options = _options(data.get("options"))
        else:
            question = _text(item, MAX_QUESTION_CHARS)
            field = None
            options = []

        if not question or question in seen:
            continue
        if field and allowed is not None and field not in allowed:
            field = None

        seen.add(question)
        out.append({"question": question, "field": field, "options": options})

    return out


def has_choices(items: list[dict[str, Any]]) -> bool:
    """是否至少有一项带候选。

    没有候选时前端只剩一排输入框——那种情况下正文必须自己把问题说清楚，
    所以正文的处理方式要跟着这个结果走。
    """
    return any(item.get("options") for item in items)


# ---------------------------------------------------------------- 回答匹配

_PUNCT = " \t\r\n　，。、；：！？,.;:!?「」『』（）()【】[]{}<>《》\"'`"


def _squash(text: str) -> str:
    """去空白与常见标点、转小写。

    用户不会照着按钮原样打字：「设计文档」「design_doc」「design doc」都是
    同一个意思。归一化之后才有可比性。
    """
    lowered = (text or "").lower()
    return "".join(char for char in lowered if char not in _PUNCT)


# 最长公共片段的下限。低于 6 个字，中文里随便两句话都能撞上
# （「用哪个」「是什么」这种），匹配就成了噪声源。
_MIN_OVERLAP = 6


def _longest_common(left: str, right: str) -> int:
    """最长公共连续片段长度。两边都在 60 字以内，二次方枚举足够。"""
    if not left or not right:
        return 0

    best = 0
    previous = [0] * (len(right) + 1)

    for left_char in left:
        current = [0] * (len(right) + 1)
        for index, right_char in enumerate(right, start=1):
            if left_char == right_char:
                current[index] = previous[index - 1] + 1
                if current[index] > best:
                    best = current[index]
        previous = current

    return best


def resolve_answer(
    message: str, items: list[dict[str, Any]]
) -> dict[str, Any] | None:
    """把用户这一句话对上上一轮追问里的某个选项。

    命中规则，从强到弱：

    1. 整句等于某个 `value` 或 `label`（归一化后）；
    2. 整句唯一地包含某个 `value` 或 `label`（「我要设计文档」命中「设计文档」）。

    多命中一律不解析。猜错比不猜更贵——猜错会把任务带到一个用户没选的
    方向上，而不解析最多是多问一次。

    返回 `{"question", "field", "label", "value"}`；对不上返回 None。
    """
    text = _squash(message)
    if not text:
        return None

    exact: list[tuple[dict[str, Any], dict[str, str]]] = []
    partial: list[tuple[dict[str, Any], dict[str, str], int]] = []

    for item in items or []:
        if not isinstance(item, dict):
            continue
        for option in item.get("options") or []:
            if not isinstance(option, dict):
                continue
            label = str(option.get("label") or "")
            value = str(option.get("value") or "")
            targets = {_squash(label), _squash(value)} - {""}

            if text in targets:
                exact.append((item, option))
                continue

            # 整句包含 label/value：用户多半是在原样复述，这是最强的非精确信号。
            if any(target and target in text for target in targets):
                partial.append((item, option, 10_000))
                continue

            # 都没整段包含时，看最长公共片段。用户常把 label 改写成自己的话
            # （「我要一份设计文档，讲清思路」对「写一份产品/设计文档，讲清…」），
            # 逐字相等对不上，但共享的片段足够长就已经说明是哪一个。
            longest = max(
                (_longest_common(a, text) for a in targets if a), default=0
            )
            if longest >= _MIN_OVERLAP:
                partial.append((item, option, longest))

    picked: list[tuple[dict[str, Any], dict[str, str]]] = exact

    if not picked and partial:
        # 取共享片段最长的那一个；并列说明两句话都说得通，不猜。
        best = max(entry[2] for entry in partial)
        winners = [entry for entry in partial if entry[2] == best]
        if len(winners) == 1:
            picked = [(winners[0][0], winners[0][1])]

    if len(picked) != 1:
        return None

    item, option = picked[0]
    return {
        "question": item.get("question") or "",
        "field": item.get("field"),
        "label": option.get("label") or "",
        "value": option.get("value") or option.get("label") or "",
    }


def describe_pending(
    pending: dict[str, Any] | None,
    answer: dict[str, Any] | None,
) -> str:
    """把「上一轮问了什么 + 这一轮答了什么」写成给规划器看的一段话。

    为什么不是让模型自己从历史里读：历史里只剩下「用户说了 design_doc」
    这个孤零零的词，没有「这是对哪个问题的回答」。给它结构化的锚点，
    它才不会把同一个问题再问一遍。
    """
    if not isinstance(pending, dict):
        return ""

    lines = ["[上一轮追问]", f"问题：{pending.get('question') or ''}"]

    for item in pending.get("items") or []:
        if not isinstance(item, dict):
            continue
        options = item.get("options") or []
        if not options:
            continue
        rendered = "；".join(
            f"{option.get('label')}（{option.get('value')}）"
            for option in options
            if isinstance(option, dict)
        )
        field = item.get("field")
        lines.append(f"选项{('·' + field) if field else ''}：{rendered}")

    if answer:
        lines.append(
            f"[用户本轮的回答] {answer.get('label')}（{answer.get('value')}）"
            "——这是对上面那个问题的回答，不要再问一遍。"
        )
    else:
        lines.append("[用户本轮的回答] 没有对上任何选项，按原话理解，不要重复原问题。")

    return "\n".join(lines)


def describe_options(pending: dict[str, Any] | None) -> str:
    """连续追问多轮之后的降级正文：把选项列全，让人照着回。

    这不是「更好看的追问」，而是**停止再问同一个问题**的兜底。
    """
    if not isinstance(pending, dict):
        return ""

    lines = [str(pending.get("question") or "请确认以下信息：")]

    index = 0
    for item in pending.get("items") or []:
        if not isinstance(item, dict):
            continue
        options = [o for o in (item.get("options") or []) if isinstance(o, dict)]
        if not options:
            continue
        for option in options:
            index += 1
            lines.append(f"{index}. {option.get('label')}")

    if index:
        lines.append("回一个编号或原词即可，不必重复描述。")

    return "\n".join(lines)


def looks_same_question(current: str, previous: str) -> bool:
    """这一轮问的是不是上一轮那个问题。

    用途只有一个：判断模型有没有接住用户已经给出的答案。接了（换了个新问题）
    说明它只是在收集下一项信息，该继续；没接（把同一句换个说法再问）就该
    立刻停下，别让用户对着同一个问题答第三遍。

    判据是字符集合的 Jaccard：中文里「这份 prompt 是给谁用的？」与「这份
    prompt 的用途是什么？」共享大部分字，而「删哪些工具？」与「凭据怎么给？」
    几乎不共享。
    """
    left, right = _squash(current), _squash(previous)
    if not left or not right:
        return False
    if left == right:
        return True

    union = set(left) | set(right)
    if not union:
        return False

    return len(set(left) & set(right)) / len(union) >= 0.6


def advance(
    *,
    answer: dict[str, Any] | None,
    items: list[dict[str, Any]],
    question: str,
    previous_question: str,
    current_rounds: int,
) -> tuple[bool, int]:
    """这一轮追问算不算「重复」，以及连续无进展的轮次。

    判据是**字段**，不是句子相似度。实测教训：用户答了 `partkeeper`
    （`name` 已确认），模型接着问「类型是哪种」——这是正常推进，但两句
    都含「连接器」，按相似度会被误判成同一个问题，把正常追问压成罗列。

    轮次只在**没有进展**时累加。一个连接器要填 name / kind / base_url，
    正常收集就是三轮追问；按「每轮 +1」计，第三轮必然触发熔断，等于把
    正常流程掐死。用户答上并被用在下一步，计数归零。

    返回 `(repeated, rounds)`：`repeated=True` 时调用方直接强制列选项。
    """
    asked_fields = {
        item.get("field")
        for item in items
        if isinstance(item, dict) and item.get("field")
    }

    if answer:
        answer_field = answer.get("field")
        if answer_field:
            repeated = answer_field in asked_fields
        else:
            # 两边都没字段（纯文本追问）时退回语义判断。
            repeated = not asked_fields and looks_same_question(
                question, previous_question
            )
        if repeated:
            return True, current_rounds
        return False, 0

    return False, current_rounds + 1
