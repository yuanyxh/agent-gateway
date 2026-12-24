"""Open fact classification, anchor-worthy judgment and profile ordering helpers."""

from __future__ import annotations

from datetime import datetime
from typing import Any, Literal

FACT_COLUMN_KEYS = (
    "category",
    "slot",
    "polarity",
    "confidence",
    "anchor_worthy",
    "anchor_reason",
    "functional",
)

_SCHEMA_TEXT = {
    "zh": """实体 role：凡原文用任意语言的第一人称自指说话者本人时，该实体必须设置 role="self"，name 使用保留名 "self"，并把原文出现的自指表面形式原样保留在 aliases（不翻译、不枚举、不替换为其他语言）；事实的 subject 或 object 指向本人时必须写 "self"。无自我指代时省略 role。
实体 type 使用开放简短描述，不预设固定类别列表。
事实字段：
- category：开放描述标签，用简短词语概括事实类别，不预设类别枚举
- slot：属性维度名；同一主体下只能取一个值的属性填稳定槽名，多值属性留空字符串
- polarity：positive、negative、neutral；否定陈述必须为 negative
- confidence：0.0 到 1.0，表示把握程度
- anchor_worthy：布尔值，默认 false。仅当来源核心直接陈述主体自身可跨情境保持的一般性画像属性时才为 true：须同时满足主体自身绑定、脱离当前任务/会话仍成立、来源直接陈述、来源陈述对象是主体自身、命题属于主体自身持久画像而非情境或外部归属、来源以一般性属性陈述、未来无关会话有画像价值；任意领域与维度开放，不设属性、类别、关键词或来源标题白名单；来源体裁不决定真假，来源核心是对主体持久属性的纠正或确认时可满足；情境中的行为、评价、选择、要求、反馈、计划、观点、一次性发生或当前状态即使被概括为一般标签也为 false；来源描述主体在特定语境下对某个具体对象、主题或事项的一次性反应、顾虑、计划、判断、评价或选择属于情境句或当前状态，不得由单次对象语境自行升级为“持久”“长期”或“一贯”属性，除非来源直接以跨情境的一般属性或倾向陈述它而非针对当时对象；由多条记录归纳、模式命名或从行为推断特质为 false；指令、要求、规则、风格约束、对助手行为的要求、记忆系统自身元数据为 false；来源中转述、引用其他记忆、记录、标签或他人结论的二手陈述，或把某个偏好、评价作为当次任务背景、依据或理由引用的，不构成当前来源自身对主体画像的直接陈述（source_direct 与 source_about_subject 为 false），除非当前来源的核心就是直接陈述该主体画像；长期职责或关系本身的事实及其起止时间、归属等关系细节属于该持久属性的组成部分，不因包含日期、项目或关系名称而自动判为情境句，长期职责或关系即使限定在具体项目、组织或关系范围或带有起止时间仍可为持久属性，纯当前项目分工或任务归属仅指当次任务中的临时分工与归属而不指主体的长期职责或关系本身；外部环境、工具、设备、账号、平台或项目状态的配置、标识、清单、归属或操作记录一律为 false，即使以主体名义、写成主体拥有、使用、身份或由来源直接陈述也不转为个体自身属性；若来源把软件、工具、终端或设备作为机器、系统、配置或操作环境中的现状、可用性或清单来描述，或从场景、操作或问题处理上下文归纳主体使用某工具，属于外部环境上下文，不是主体画像，不得因来源出现“仅”“使用”“长期”等措辞或对象客观上存在于主体环境就判 true；这里的环境清单指机器、系统、配置或操作环境的可用性、安装状态或资源清单，不包括来源直接陈述主体自身长期持有或使用的个人物品，个人持有物即使以多项并举、分件或规格细节陈述仍属于主体自身长期属性，不因列举、分件或细节而视为环境清单或失去陈述重点；只有来源核心直接以主体自身长期属性、偏好或持有物为陈述重点且不是机器或场景现状或操作记录时才可满足，不要求来源体裁是画像介绍，来源在核实、纠正或确认语境中直接断言主体长期属性、偏好或持有物即满足该重点；长期持有或使用的具体个人对象、长期职责本身可以是主体画像属性，具体性、单件、并列列举或非聚合表述不构成否定理由；个人持有或使用物须是来源核心直接以主体自身对该物的长期持有或使用为陈述对象，而非外部环境或工具设备的状态、配置、清单或操作记录；长期职责须是来源核心直接陈述的主体角色或职责；无法确定时省略
- source_about_subject：布尔值。来源核心是否直接以主体自身或其持久属性为陈述对象，而非主要记录或讨论任务、事件、工具或项目、议题、决策或第三方；来源核心对主体持久属性的纠正或确认可为 true；来源中转述、引用其他记忆、记录、标签或他人结论，或把偏好、评价作为当次任务背景、依据、理由引用的，source_about_subject 与 source_direct 为 false，除非当前来源核心就是直接陈述该主体画像；来源主要描述机器、系统、配置或操作环境中的软件、工具、终端或设备现状、可用性或清单（不含来源直接陈述的主体个人持有物），或从场景、操作或问题处理上下文归纳工具使用，source_about_subject 为 false；来源在核实、纠正或确认语境中直接断言主体长期属性、偏好或持有物仍可为 true；不按来源体裁判断
- personal_attribute：布尔值。事实是否陈述主体自身可跨情境保持的一般性画像属性、身份、关系、长期倾向或标准，而非某次任务、事件、议题或场景中的行为、评价、选择、要求、反馈、计划、观点、一次性发生或当前状态；来源描述主体在特定语境下对某个具体对象、主题或事项的一次性反应、顾虑、计划、判断、评价或选择属于情境句或当前状态，不得由单次对象语境自行升级为“持久”“长期”或“一贯”属性，除非来源直接以跨情境的一般属性或倾向陈述它而非针对当时对象；长期职责或关系本身的事实及其起止时间、归属等关系细节属于该持久属性的组成部分，不因包含日期、项目或关系名称而判为情境句，长期职责或关系即使限定在具体项目、组织或关系范围或带有起止时间仍可为持久属性，纯当前项目分工或任务归属仅指当次任务中的临时分工与归属而不指主体的长期职责或关系本身；若来源描述机器、系统、配置或操作环境中的软件、工具、终端或设备现状、可用性或清单（不含来源直接陈述的主体个人持有物），或从场景、操作或问题处理上下文归纳工具使用，属于外部环境上下文，personal_attribute 为 false；个人持有物即使以多项并举、分件或规格细节陈述仍可属于主体自身长期属性；来源在核实、纠正或确认语境中直接断言主体长期属性、偏好或持有物时，不因来源体裁而否定；单次行为、经历或事件本身不能直接推断持续身份，主体针对某个具体议题、对象或事项提出的观点、理论、概念、原则或设计主张属于议题内容或情境句，即使写成某人认为、理念、长期原则、偏好或标准，也不得由单次分享或讨论语境升格为主体的一般性倾向，为 false；对具体议题的主张不能因被表述为一般性观点、理念或标准而放行；长期持有或使用的具体个人对象、长期职责本身可为画像属性，具体性、单件、并列列举或非聚合表述不构成否定理由；只有来源核心直接以主体自身长期属性陈述个人持有或使用物、身份、关系或职责时为 true
- stable_general：布尔值。来源是否直接以主体一般性或持续性的属性陈述它，而非单次发生、一次性情境或由行为、选择、结果归纳推断；来源描述主体在特定语境下对某个具体对象、主题或事项的一次性反应、顾虑、计划、判断、评价或选择不属于一般性或持续性属性，不得由单次对象语境自行升级为“持久”“长期”或“一贯”属性，除非来源直接以跨情境的一般属性或倾向陈述它而非针对当时对象；长期职责或关系本身及其起止时间、归属等关系细节不因包含日期、项目或关系名称而自动视为单次发生，长期职责或关系即使限定在具体项目、组织或关系范围或带有起止时间仍可为一般性属性，纯当前项目分工或任务归属仅指当次任务中的临时分工与归属而不指主体的长期职责或关系本身
- profile_value：布尔值。脱离当前语境后，在未来无关会话中放入主体画像卡是否仍有助于理解主体；仅对当时任务、主题、对象或环境有用的为 false
- anchor_reason：一句话引用来源直接依据，说明该事实为何属于主体跨情境的一般性画像、来源如何直接以主体为陈述对象且脱离当前语境仍成立；不得只写类别标签或空泛判断；anchor_worthy=true 须 subject_bound、session_independent、source_direct、source_about_subject、personal_attribute、stable_general、profile_value 均为 true 且理由非空
- functional：布尔值。主体与 predicate 通常只能同时成立一个客体时为 true；可同时有多个客体时为 false；无法判断时省略""",
    "en": """Entity role: when the source uses a first-person self-reference in any language for the speaker, set role="self" on that entity, set name to the reserved token "self", and preserve the original surface form(s) verbatim in aliases (do not translate, enumerate, or replace them with another language); any fact subject or object referring to the speaker must use "self". Omit role when there is no self-reference.
Entity type uses an open short descriptor without a preset category list.
Fact fields:
- category: open descriptor label summarizing the fact in a short phrase; no preset category enumeration
- slot: attribute dimension name; use a stable slot name only when the subject holds a single value for it, otherwise an empty string
- polarity: positive, negative, neutral; negations must be negative
- confidence: 0.0 to 1.0 certainty
- anchor_worthy: boolean, default false. True only when the source's core directly states a general profile attribute that the anchor subject keeps across contexts, with all of the following: bound to the subject itself, holds outside the current task/session, directly stated by the source, the source's statement target is the subject itself, the proposition belongs to the subject's own lasting profile rather than a situation or external affiliation, stated as a general attribute, and useful for the subject's profile in unrelated future conversations. Any domain and dimension is open, with no attribute, category, keyword or source-title whitelist; source genre does not determine truth, and a source core that corrects or confirms a lasting attribute of the subject may qualify; behavior, evaluation, choice, requirement, feedback, plan, opinion, one-off occurrence or current state in a situation is false even if generalized into a label; a source describing the subject's one-off reaction, concern, plan, judgment, evaluation or choice toward a specific object, topic or matter in a particular context is a situational sentence or current state and must not be upgraded by the single-object context itself into a persistent, long-term or consistent attribute unless the source directly states it as a cross-context general attribute or tendency rather than about the object at that time; inference, pattern naming or trait inference from multiple records is false; instructions, requirements, rules, style constraints, requirements on assistant behavior and memory-system metadata are false; when the source relays, quotes or cites another memory, record, label or another party's conclusion (a second-hand statement), or cites a preference or evaluation as background, basis or reason for the current task, it is not the current source's own direct statement of the subject's profile (source_direct and source_about_subject are false) unless the current source's core directly states that profile; a fact about a long-term responsibility or relationship itself, including its start/end time and affiliation details, is part of that lasting attribute and does not automatically become situational because it contains a date, project or relationship name, a long-term responsibility or relationship may still be a lasting attribute even when limited to a specific project, organization or relationship scope or carrying a start/end time, while pure current project assignment or task ownership refers only to temporary assignment or ownership in the current task and not the subject's long-term responsibility or relationship itself; configurations, identifiers, lists, affiliations or operation records of external environment, tools, devices, accounts, platforms or project state are always false even when attributed to the subject, worded as owning, using or identity, or directly stated by the source, and never become attributes of the subject itself; where the source describes software, tools, terminals or devices as the current state, availability or list of a machine, system, configuration or operating environment, or infers the subject's use of a tool from a scenario, operation or problem-handling context, it is external environment context and not a subject profile, and must not be marked true merely because the source says only, use or long-term or because the object objectively exists in the subject's environment; an environment list here means availability, installation state or resource inventory of a machine, system, configuration or operating environment, and does not include personal items the source directly states the subject owns or uses long-term, while personal holdings remain part of the subject's own lasting attributes even when stated across multiple items, as separate parts or with specification details, and are not treated as an environment list or as lacking statement focus because of enumeration, parts or detail; it qualifies when the source core directly makes the subject's own long-term attribute, preference or holding its statement focus and not machine or scenario state or an operation record, and the source genre need not be a profile introduction, a source that directly asserts a long-term attribute, preference or holding in a verification, correction or confirmation context meeting that focus; long-term owned or used specific personal objects and long-term responsibilities themselves can be profile attributes, and specificity, being a single item, parallel enumeration or non-aggregate phrasing is not a reason to reject; a personal holding or use item must be the source core's direct statement of the subject's own long-term holding or use of that object rather than the state, configuration, list or operation record of external environment or tools and devices; a long-term responsibility must be the subject role or responsibility directly stated by the source core; omit when uncertain
- source_about_subject: boolean. Whether the source's core directly takes the subject itself or its lasting attribute as the statement target, rather than mainly recording or discussing a task, event, tool or project, topic, decision or third party; a source core that corrects or confirms a lasting attribute of the subject may be true; when the source relays, quotes or cites another memory, record, label or another party's conclusion, or cites a preference or evaluation as background, basis or reason for the current task, source_about_subject and source_direct are false unless the current source's core directly states that profile; when the source mainly describes the current state, availability or list of software, tools, terminals or devices in a machine, system, configuration or operating environment (excluding personal items the source directly states the subject owns), or infers tool use from a scenario, operation or problem-handling context, source_about_subject is false; a source that directly asserts a long-term attribute, preference or holding in a verification, correction or confirmation context may still be true; do not decide by source genre
- personal_attribute: boolean. Whether the fact states a general profile attribute, identity, relationship, long-term tendency or standard the subject keeps across contexts, rather than behavior, evaluation, choice, requirement, feedback, plan, opinion, one-off occurrence or current state in a task, event, topic or scenario; a source describing the subject's one-off reaction, concern, plan, judgment, evaluation or choice toward a specific object, topic or matter in a particular context is a situational sentence or current state and must not be upgraded by the single-object context itself into a persistent, long-term or consistent attribute unless the source directly states it as a cross-context general attribute or tendency rather than about the object at that time; a fact about a long-term responsibility or relationship itself, including its start/end time and affiliation details, is part of that lasting attribute and does not automatically become situational because it contains a date, project or relationship name, a long-term responsibility or relationship may still be a lasting attribute even when limited to a specific project, organization or relationship scope or carrying a start/end time, while pure current project assignment or task ownership refers only to temporary assignment or ownership in the current task and not the subject's long-term responsibility or relationship itself; where the source describes software, tools, terminals or devices as the current state, availability or list of a machine, system, configuration or operating environment (excluding personal items the source directly states the subject owns), or infers tool use from a scenario, operation or problem-handling context, it is external environment context and personal_attribute is false; personal holdings may still be the subject's own lasting attributes even when stated across multiple items, as separate parts or with specification details; a source that directly asserts a long-term attribute, preference or holding in a verification, correction or confirmation context is not rejected by genre; a single behavior, experience or event cannot directly infer a lasting identity, and a view, theory, concept, principle or design claim the subject raises about a specific topic, object or matter is topic content or a situational sentence and false even if written as the subject's view, philosophy, long-term principle, preference or standard, and must not be upgraded by a single sharing or discussion context into a general tendency; a claim about a specific topic is not accepted merely because it is phrased as a general view, philosophy or standard; long-term owned or used specific personal objects and long-term responsibilities themselves can be profile attributes, and specificity, being a single item, parallel enumeration or non-aggregate phrasing is not a reason to reject; true only when the source core directly states a personal holding or use item, identity, relationship or responsibility as a lasting attribute of the subject itself
- stable_general: boolean. Whether the source directly states it as a general or continuous attribute of the subject, rather than a single occurrence, one-off situation or inference from behavior, choice or result; a source describing the subject's one-off reaction, concern, plan, judgment, evaluation or choice toward a specific object, topic or matter in a particular context is not a general or continuous attribute and must not be upgraded by the single-object context itself into a persistent, long-term or consistent attribute unless the source directly states it as a cross-context general attribute or tendency rather than about the object at that time; a long-term responsibility or relationship itself and its start/end time or affiliation details do not automatically count as a single occurrence because they contain a date, project or relationship name, a long-term responsibility or relationship may still be a general attribute even when limited to a specific project, organization or relationship scope or carrying a start/end time, while pure current project assignment or task ownership refers only to temporary assignment or ownership in the current task and not the subject's long-term responsibility or relationship itself
- profile_value: boolean. Whether, detached from the current context, putting it in the subject's profile card in an unrelated future conversation still helps understand the subject; useful only for the task, topic, object or environment at that time is false
- anchor_reason: one sentence citing direct evidence in the source to explain why the fact is a cross-context general profile attribute of the subject, how the source directly takes the subject as the statement target and why it still holds outside the current context; do not write only a category label or vague judgment; anchor_worthy=true requires subject_bound, session_independent, source_direct, source_about_subject, personal_attribute, stable_general and profile_value all true with a non-empty reason
- functional: boolean. True when the subject and predicate normally hold one active object at a time; false when multiple objects can coexist; omit when uncertain""",
}


def schema_text(lang: str = "zh-Hans") -> str:
    """Render the shared extraction schema for prompt templates."""
    return _SCHEMA_TEXT["en" if str(lang).lower().startswith("en") else "zh"]


def normalize_category(value: Any) -> str:
    return str(value or "").strip().lower()


def normalize_slot(value: Any) -> str:
    return str(value or "").strip().lower()


def normalize_polarity(value: Any) -> str:
    return str(value or "").strip().lower()


def normalize_confidence(value: Any) -> float | None:
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return None
    return max(0.0, min(1.0, float(value)))


def normalize_flag(value: Any) -> int | None:
    if value is None:
        return None
    if isinstance(value, bool):
        return 1 if value else 0
    if isinstance(value, (int, float)):
        return 1 if value else 0
    text = str(value).strip().lower()
    if text in ("true", "yes", "y", "1"):
        return 1
    if text in ("false", "no", "n", "0"):
        return 0
    return None


def normalize_reason(value: Any) -> str:
    return str(value or "").strip()


def fact_columns(fact: dict[str, Any]) -> dict[str, Any]:
    columns = {
        "category": normalize_category(fact.get("category")),
        "slot": normalize_slot(fact.get("slot")),
        "polarity": normalize_polarity(fact.get("polarity")),
        "confidence": normalize_confidence(fact.get("confidence")),
        "anchor_worthy": normalize_flag(fact.get("anchor_worthy")),
        "anchor_reason": normalize_reason(fact.get("anchor_reason")),
        "functional": normalize_flag(fact.get("functional")),
    }
    if columns["anchor_worthy"] == 1 and not columns["anchor_reason"]:
        columns["anchor_worthy"] = None
    return columns


def merge_fact_columns(
    base: tuple[Any, ...],
    incoming: tuple[Any, ...],
    *,
    prefer: Literal["incoming", "base"],
) -> tuple[Any, ...]:
    """Merge the seven fact columns under the caller's precedence policy."""
    (
        base_category,
        base_slot,
        base_polarity,
        base_confidence,
        base_worthy,
        base_reason,
        base_functional,
    ) = base
    (
        src_category,
        src_slot,
        src_polarity,
        src_confidence,
        src_worthy,
        src_reason,
        src_functional,
    ) = incoming
    if prefer == "incoming":
        return (
            src_category or (base_category or ""),
            src_slot or (base_slot or ""),
            src_polarity or (base_polarity or ""),
            src_confidence if src_confidence is not None else base_confidence,
            src_worthy if src_worthy is not None else base_worthy,
            src_reason or (base_reason or ""),
            src_functional if src_functional is not None else base_functional,
        )
    category = (
        base_category
        if base_category not in ("", "other")
        else (src_category or base_category)
    )
    confidences = [c for c in (base_confidence, src_confidence) if c is not None]
    return (
        category,
        base_slot or src_slot,
        base_polarity or src_polarity,
        max(confidences) if confidences else None,
        base_worthy if base_worthy is not None else src_worthy,
        base_reason or src_reason,
        base_functional if base_functional is not None else src_functional,
    )


LEGACY_SINGLE_VALUE_SLOTS = frozenset(
    {"residence", "spouse", "birthday", "employer", "occupation"}
)
LEGACY_MULTI_VALUE_SLOTS = frozenset({"preference"})


def is_functional(slot: str, functional: Any) -> bool:
    flag = normalize_flag(functional)
    if flag is not None:
        return bool(flag)
    slot_text = normalize_slot(slot)
    if not slot_text or slot_text in LEGACY_MULTI_VALUE_SLOTS:
        return False
    return True


def _valid_from_ts(value: str | None) -> float:
    text = str(value or "").strip()
    if not text:
        return 0.0
    try:
        parsed = datetime.fromisoformat(text.replace("Z", "+00:00"))
    except ValueError:
        return 0.0
    if parsed.tzinfo is None:
        parsed = parsed.astimezone()
    return parsed.timestamp()


def profile_sort_key(
    *,
    category: str = "",
    confidence: float | None,
    valid_from: str | None,
    supports: int,
    evidence_count: int,
    edge_id: int,
    anchor_worthy: bool | None = True,
    functional: bool | None = None,
) -> tuple[int, float, int, float, int]:
    """Structural ordering: evidence first, then confidence, support and recency."""
    evidence_rank = 0 if int(evidence_count or 0) > 0 else 1
    conf = float(confidence) if isinstance(confidence, (int, float)) else 0.0
    return (
        evidence_rank,
        -conf,
        -int(supports or 0),
        -_valid_from_ts(valid_from),
        int(edge_id or 0),
    )
