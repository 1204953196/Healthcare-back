"""领域服务：问题理解。

输入一句话，输出「问的是谁 + 想知道什么」。

流程三步：
    1. 用词典找出句子里出现的所有实体（最长优先）
    2. 按实体类别判定用户意图：疾病看关键词，其他对象看默认问法
    3. 挑出最可信的一个组合，包装成 Interpretation

判不出来不抛异常，返回 Interpretation.unrecognized()——「没听懂」是正常结果，
后面会走开放式问答兜底，而不是让用户看到报错。
"""

from __future__ import annotations

import logging
from dataclasses import dataclass

from app.contexts.consultation.domain.model.entity_dictionary import EntityMatch
from app.contexts.consultation.domain.model.interpretation import Interpretation
from app.contexts.consultation.domain.model.qa_type import HealthObject, QaType
from app.contexts.consultation.domain.model.question import Question
from app.contexts.consultation.domain.port.entity_dictionary import EntityDictionaryPort
from app.contexts.consultation.domain.service.conversation_memory import split_anchor
from app.contexts.consultation.domain.service.intent_rules import (
    ADVICE_KEYWORDS,
    DEFAULT_INTENT,
    EAT_LIMIT_HINTS,
    FOOD_LIMIT_KEYWORDS,
    INDICATION_INTENT_KEYWORDS,
    PRODUCER_INTENT_KEYWORDS,
    SYMPTOM_INTENT_KEYWORDS,
    asks_eat_permission,
    asks_symptom_advice,
    detect_disease_food_secondary,
    detect_disease_intent,
    first_keyword_index,
    is_population_self_contained,
)

logger = logging.getLogger(__name__)

# 置信度：说清楚了 vs 靠默认规则猜的
CONFIDENCE_EXPLICIT = 1.0
CONFIDENCE_DEFAULT = 0.8

# 同样长度时谁优先。「高血压引起的头晕」这种句子两个都命中，按疾病理解更稳妥
OBJECT_PRIORITY: dict[HealthObject, int] = {
    HealthObject.DISEASE: 0,
    HealthObject.SYMPTOM: 1,
    HealthObject.DRUG: 2,
    HealthObject.CHECK: 3,
    HealthObject.FOOD: 4,
    HealthObject.DEPARTMENT: 5,
    HealthObject.PRODUCER: 6,
    HealthObject.OTHER: 7,
}

# 厂商不作问答主语：用户不会拿厂商名去提问，厂商只作为「某药有哪些厂家」的答案出现。
# 主语仍是药品；命中厂商侧关键词时走 DRUG_TO_PRODUCER（见 _resolve_with_keywords）。
# 图谱里药品→厂商归属关系（produced_by）就绪前，这条链路查不到数据，会如实回退到「依据不足」。
UNSUPPORTED_OBJECTS = {HealthObject.PRODUCER}


@dataclass(frozen=True)
class _Resolved:
    """关键词判定结果：主问法、置信度，以及一句话里顺带问到的其它问法。"""

    qa_type: QaType
    confidence: float
    secondary: tuple[QaType, ...] = ()


def _asks_for_advice(text: str) -> bool:
    """是不是在问「怎么办 / 怎么改善 / 要注意什么」。

    只看本轮那句话（现在是追问时会被 ConversationMemory 拼成「主题句 追问」）：
    不切开就会把上一轮的「怎么办」算到这一轮头上。
    """
    _, current = split_anchor(text)
    return any(word in current for word in ADVICE_KEYWORDS)


def _intent_scopes(text: str) -> list[str]:
    """意图判定的顺序：先本轮原话，再整句（含上一轮主题句）。

    多轮追问会被拼成「上一轮的主题句 + 本轮追问」。只按整句扫关键词有两个坑：

        上一轮的意图劫持这一轮——上一轮问「吃什么药」，这一轮问「那孕妇能吃吗」，
        「吃什么药」排在规则表前面，会把饮食问题答成药品；
        上一轮的关键词误命中——主题句里的「怎么办」会让这一轮的普通提问也走建议类。

    所以先从本轮看起；本轮没说出意图，再退到整句。后者不是妥协，
    正是「追问沿袭上一轮问法」的语义：用户只问「那孕妇呢」，意图就是上一轮的意图。
    """
    anchor, current = split_anchor(text)
    if anchor == current:
        return [current]
    return [current, text]


class QuestionClassifier:
    def __init__(self, dictionaries: EntityDictionaryPort) -> None:
        # 词典从端口来，不在这里 new 具体实现——领域不关心它从 Neo4j 还是文件加载
        self._dictionaries = dictionaries

    def classify(self, question: Question) -> Interpretation:
        dictionary = self._dictionaries.load()
        if not dictionary:
            logger.warning("实体词典为空，无法进行问题理解")
            return Interpretation.unrecognized()

        matches = [
            item for item in dictionary.match(question.text) if item.object_type not in UNSUPPORTED_OBJECTS
        ]
        matches = self._dedupe(matches)
        if not matches:
            logger.debug("问题未识别出实体：%s", question.text)
            return Interpretation.unrecognized()

        # 实体从整句里找（追问的「它」要靠上一轮的主题才能落地），
        # 但本轮自己点了名的对象优先：上一轮聊高血压、这一轮问「糖尿病怎么预防」，
        # 不能因为主题句拼在前面就继续答高血压。
        anchor, current = split_anchor(question.text)
        own = [item for item in matches if item.name in current]
        if is_population_self_contained(current) and own:
            # 「孕妇能吃杏仁吗」自带人群 + 对象，是本轮的新主题。
            # 上一轮的疾病实体和意图都不再沿袭，否则会被判成上一轮疾病的忌口清单。
            #
            # 但「自带对象」必须是真的认得出的对象：图谱里没有「盐」，
            # 「那孕妇能吃盐吗」如果也按新主题处理，就等于把上一轮的高血压丢了，
            # 整句话变成「没听懂」。认得出来才另起主题，认不出就老实沿袭上文。
            matches = own
            scopes = [current]
        else:
            if anchor != current:
                matches = own or matches
            # 意图从本轮原话先找，找不到再沿袭上一轮——两件事的取词范围不一样
            scopes = _intent_scopes(question.text)

        # 先把「说清楚了意图」的候选捞出来，只要有一个，就不用退而求其次
        explicit = self._pick_explicit(scopes, matches)
        if explicit is not None:
            return explicit

        return self._pick_default(question.text, scopes, matches)

    # ------------------------------------------------------------------ 内部
    @staticmethod
    def _dedupe(matches: list[EntityMatch]) -> list[EntityMatch]:
        """同名实体只留一个。

        图谱里有不少名字既是疾病又是症状（比如「咳嗽」）。这类词用户说出口时
        多半是在描述自己的感受，按症状理解更贴近本意；真正的疾病名（高血压、
        糖尿病）不会出现在症状表里，所以不会误伤。
        """
        kept: dict[str, EntityMatch] = {}
        for item in matches:
            existing = kept.get(item.name)
            if existing is None or (
                item.object_type is HealthObject.SYMPTOM and existing.object_type is HealthObject.DISEASE
            ):
                kept[item.name] = item
        return list(kept.values())

    @staticmethod
    def _order(matches: list[EntityMatch]) -> list[EntityMatch]:
        return sorted(matches, key=lambda item: (-item.length, OBJECT_PRIORITY[item.object_type]))

    def _pick_explicit(
        self, scopes: list[str], matches: list[EntityMatch]
    ) -> Interpretation | None:
        """用户把「想知道什么」说清楚了的情况。"""
        # 症状优先： 「咳嗽可能是什么病」里既有症状也有「是什么」，
        # 先判症状反查，否则会被疾病的「描述」规则抢走
        symptom = self._symptom_with_intent(scopes, matches)
        if symptom is not None:
            return Interpretation(
                subject_object=symptom.object_type,
                subject_name=symptom.name,
                qa_type=QaType.SYMPTOM_TO_DISEASE,
                confidence=CONFIDENCE_EXPLICIT,
            )

        for match in self._order(matches):
            resolved = self._resolve_with_keywords(match, scopes)
            if resolved is not None:
                return Interpretation(
                    subject_object=match.object_type,
                    subject_name=match.name,
                    qa_type=resolved.qa_type,
                    confidence=resolved.confidence,
                    secondary_qa_types=resolved.secondary,
                )

        # 症状 + 建议类诉求（「怎么办」「怎么治疗」「怎么缓解」）。
        # 放在疾病/其它对象的关键词判定之后：同一句里既有疾病又有症状时
        # （「高血压引起的头痛怎么办」），主语应是那个说得更明确的疾病，
        # 由上面的疾病规则先接走，这里只承接「主语确实只有症状」的情况。
        # 判成 SYMPTOM_ADVICE 而不是 SYMPTOM_TO_DISEASE，是因为用户要的不是
        # 一串病名，而是「该注意什么、该挂哪个科」；也不是 OPEN_QUESTION，
        # 因为文献没这类语料时会直接答「查不到」，把图谱里已知的关系也丢掉了。
        advice = self._symptom_advice(scopes, matches)
        if advice is not None:
            return Interpretation(
                subject_object=advice.object_type,
                subject_name=advice.name,
                qa_type=QaType.SYMPTOM_ADVICE,
                confidence=CONFIDENCE_EXPLICIT,
            )
        return None

    @staticmethod
    def _symptom_advice(scopes: list[str], matches: list[EntityMatch]) -> EntityMatch | None:
        """症状 + 「怎么办/怎么治疗」 → 处理建议。

        只看本轮原话：上一轮的「怎么办」不能算到这一轮的普通问法头上，
        与 `_asks_for_advice`、`_symptom_with_intent` 的取值口径保持一致。
        """
        if not asks_symptom_advice(scopes[0]):
            return None
        for match in matches:
            if match.object_type is HealthObject.SYMPTOM:
                return match
        return None

    @staticmethod
    def _symptom_with_intent(
        scopes: list[str], matches: list[EntityMatch]
    ) -> EntityMatch | None:
        # 问「怎么办」时不能按「症状→疾病」作答：用户要的是处理建议，不是一串病名
        if _asks_for_advice(scopes[0]):
            return None
        for match in matches:
            if match.object_type is HealthObject.SYMPTOM and any(
                word in scope for scope in scopes for word in SYMPTOM_INTENT_KEYWORDS
            ):
                return match
        return None

    def _pick_default(
        self, text: str, scopes: list[str], matches: list[EntityMatch]
    ) -> Interpretation:
        """关键词没命中，按业务规则 10.2 套默认问法。

        但默认问法都是「查图谱的某个字段」，用户要是问「怎么改善」「要注意什么」，
        套上去只会答偏（实测：「失眠有什么办法改善」会被答成「失眠可能相关的疾病」）。
        这类诉求按对象分开处理：
            疾病  图谱有「预防」字段，日常注意/怎么改善落在这里最贴题
            症状  没有属性字段，但可以组合作答（可能疾病 + 就诊科室），走处理建议
            其它  药品、检查、食品都没有对应字段，交给开放式问答（FR-021）走文献
        """
        advice = _asks_for_advice(text)
        for match in self._order(matches):
            qa_type = DEFAULT_INTENT.get(match.object_type)
            if qa_type is None:
                continue
            if advice:
                if match.object_type is HealthObject.DISEASE:
                    qa_type = QaType.DISEASE_PREVENT
                elif match.object_type is HealthObject.SYMPTOM:
                    qa_type = QaType.SYMPTOM_ADVICE
                else:
                    qa_type = QaType.OPEN_QUESTION
            return Interpretation(
                subject_object=match.object_type,
                subject_name=match.name,
                qa_type=qa_type,
                confidence=CONFIDENCE_DEFAULT,
            )
        return Interpretation.unrecognized()

    @staticmethod
    def _resolve_with_keywords(
        match: EntityMatch, scopes: list[str]
    ) -> _Resolved | None:
        """按实体类别找关键词。返回 None 表示「这类对象没听到明确意图」。"""
        if match.object_type is HealthObject.DISEASE:
            for scope in scopes:
                qa_type = detect_disease_intent(scope)
                if qa_type is not None:
                    secondary = detect_disease_food_secondary(qa_type, scope)
                    return _Resolved(
                        qa_type,
                        CONFIDENCE_EXPLICIT,
                        (secondary,) if secondary else (),
                    )
            return None

        if match.object_type is HealthObject.FOOD:
            # 食品多半是被问「能吃吗 / 忌口吗」，有否定或疑问就是限制关系
            if any(
                word in scope
                for scope in scopes
                for word in (*FOOD_LIMIT_KEYWORDS, *EAT_LIMIT_HINTS)
            ) or asks_eat_permission(scopes[0]):
                return _Resolved(QaType.FOOD_LIMIT_DISEASE, CONFIDENCE_EXPLICIT)
            return None  # 没听到限制含义，走默认（推荐）

        if match.object_type is HealthObject.DRUG:
            return _resolve_drug(scopes)

        # 症状 / 检查 / 科室：本身就是「反查疾病」，无需额外关键词
        return None


def _resolve_drug(scopes: list[str]) -> _Resolved | None:
    """药品主语下的意图判定。

    药品有两种明确问法：`药品—疾病`（治什么病）与 `药品—厂商`（有哪些厂家），
    它们可以同时出现在一句话里。旧实现只要命中厂商词就 return，前半句被整个丢掉；
    现在按两者在句中的先后定主问法，另一问记进 secondary，交给管道逐问查询。

    顺序为什么按出现位置而不是固定优先级：用户先说哪件事，就该先答哪件事。
    """
    for scope in scopes:
        producer_at = first_keyword_index(scope, PRODUCER_INTENT_KEYWORDS)
        indication_at = first_keyword_index(scope, INDICATION_INTENT_KEYWORDS)
        if producer_at < 0 and indication_at < 0:
            continue
        if producer_at >= 0 and indication_at >= 0:
            if indication_at < producer_at:
                return _Resolved(
                    QaType.DRUG_TO_DISEASE,
                    CONFIDENCE_EXPLICIT,
                    (QaType.DRUG_TO_PRODUCER,),
                )
            return _Resolved(
                QaType.DRUG_TO_PRODUCER,
                CONFIDENCE_EXPLICIT,
                (QaType.DRUG_TO_DISEASE,),
            )
        if producer_at >= 0:
            return _Resolved(QaType.DRUG_TO_PRODUCER, CONFIDENCE_EXPLICIT)
        # 只说「治什么病」：与旧行为一致，交给默认问法（药品—疾病，置信度 0.8）。
        # 不在这里提到 1.0，是因为「能治」也可能是「能治好吗」这类别的问法。
        return None
    return None
