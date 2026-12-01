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

from app.contexts.consultation.domain.model.entity_dictionary import EntityMatch
from app.contexts.consultation.domain.model.interpretation import Interpretation
from app.contexts.consultation.domain.model.qa_type import HealthObject, QaType
from app.contexts.consultation.domain.model.question import Question
from app.contexts.consultation.domain.port.entity_dictionary import EntityDictionaryPort
from app.contexts.consultation.domain.service.intent_rules import (
    DEFAULT_INTENT,
    FOOD_LIMIT_KEYWORDS,
    SYMPTOM_INTENT_KEYWORDS,
    detect_disease_intent,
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
}

# 厂商暂时不作问答主语：图谱里药品与厂商之间没有可用的归属关系，
# 勉强作答只会给出错误答案。等有了可靠的厂商数据再放开这一项。
UNSUPPORTED_OBJECTS = {HealthObject.PRODUCER}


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

        # 先把「说清楚了意图」的候选捞出来，只要有一个，就不用退而求其次
        explicit = self._pick_explicit(question.text, matches)
        if explicit is not None:
            return explicit

        return self._pick_default(matches)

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

    def _pick_explicit(self, text: str, matches: list[EntityMatch]) -> Interpretation | None:
        """用户把「想知道什么」说清楚了的情况。"""
        # 症状优先： 「咳嗽可能是什么病」里既有症状也有「是什么」，
        # 先判症状反查，否则会被疾病的「描述」规则抢走
        symptom = self._symptom_with_intent(text, matches)
        if symptom is not None:
            return Interpretation(
                subject_object=symptom.object_type,
                subject_name=symptom.name,
                qa_type=QaType.SYMPTOM_TO_DISEASE,
                confidence=CONFIDENCE_EXPLICIT,
            )

        for match in self._order(matches):
            resolved = self._resolve_with_keywords(match, text)
            if resolved is not None:
                qa_type, confidence = resolved
                return Interpretation(
                    subject_object=match.object_type,
                    subject_name=match.name,
                    qa_type=qa_type,
                    confidence=confidence,
                )
        return None

    @staticmethod
    def _symptom_with_intent(text: str, matches: list[EntityMatch]) -> EntityMatch | None:
        for match in matches:
            if match.object_type is HealthObject.SYMPTOM and any(w in text for w in SYMPTOM_INTENT_KEYWORDS):
                return match
        return None

    def _pick_default(self, matches: list[EntityMatch]) -> Interpretation:
        """关键词没命中，按业务规则 10.2 套默认问法。"""
        for match in self._order(matches):
            qa_type = DEFAULT_INTENT.get(match.object_type)
            if qa_type is None:
                continue
            return Interpretation(
                subject_object=match.object_type,
                subject_name=match.name,
                qa_type=qa_type,
                confidence=CONFIDENCE_DEFAULT,
            )
        return Interpretation.unrecognized()

    @staticmethod
    def _resolve_with_keywords(match: EntityMatch, text: str) -> tuple[QaType, float] | None:
        """按实体类别找关键词。返回 None 表示「这类对象没听到明确意图」。"""
        if match.object_type is HealthObject.DISEASE:
            qa_type = detect_disease_intent(text)
            return (qa_type, CONFIDENCE_EXPLICIT) if qa_type else None

        if match.object_type is HealthObject.FOOD:
            # 食品多半是被问「能吃吗 / 忌口吗」，有否定词就是限制关系
            if any(word in text for word in FOOD_LIMIT_KEYWORDS):
                return QaType.FOOD_LIMIT_DISEASE, CONFIDENCE_EXPLICIT
            return None  # 没听到限制含义，走默认（推荐）

        # 症状 / 药品 / 检查 / 科室：本身就是「反查疾病」，无需额外关键词
        return None
