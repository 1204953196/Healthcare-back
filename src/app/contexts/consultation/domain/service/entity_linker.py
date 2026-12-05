"""领域服务：把用户问题里的说法链接到图谱里的标准实体名。

为什么不能只用 EntityDictionary.match？因为它是**精确子串**匹配：

    「血压高的人平时饮食要注意什么」  → 图谱里有症状「血压高」，能命中
    「高压血怎么调理」                → 图谱里只有「高血压」，字面匹配不到
    「心肌肥厚怎么治」                → 能命中症状「心肌肥厚」，但用户真正问的是治疗

实体链接要做的是「尽量找回用户可能指的那个标准名」，而不是「把每个词都
硬塞给图谱」。所以分三档，置信度依次下降：

    exact    词典精确命中（含药品剂型简称）        1.0
    anagram  同字异序（血压高 ↔ 高血压）           0.82
    fuzzy    错字/多字（高血压病 → 高血压）         0.55~0.90

只在**一个精确实体都没命中**时才启用 anagram/fuzzy。因为一旦用户已经说对了
标准名，再补一个「看起来像」的实体，只会把噪声带进后续子图召回。
"""

from __future__ import annotations

import re
from dataclasses import dataclass

from app.contexts.consultation.domain.model.entity_dictionary import EntityDictionary
from app.contexts.consultation.domain.model.interpretation import Interpretation
from app.contexts.consultation.domain.model.qa_type import HealthObject

# 同一个名字同时是疾病和症状时（咳嗽、发热…），用户多数在描述自己的感受。
# 与 QuestionClassifier._dedupe 的取向保持一致，避免两处理解出不同主语。
OBJECT_PREFERENCE: dict[HealthObject, int] = {
    HealthObject.SYMPTOM: 0,
    HealthObject.DISEASE: 1,
    HealthObject.DRUG: 2,
    HealthObject.CHECK: 3,
    HealthObject.FOOD: 4,
    HealthObject.DEPARTMENT: 5,
    HealthObject.OTHER: 6,
}

# 只对 3~8 个字的名称建索引：两字名字歧义太大，九字以上几乎不可能被口语提到
MIN_FUZZY_LENGTH = 3
MAX_FUZZY_LENGTH = 8

# 字二元组 Dice 相似度门槛。低于这个值多半只是碰巧共享一两个字
MIN_FUZZY_DICE = 0.72

_CHINESE_RUN = re.compile(r"[\u4e00-\u9fa5A-Za-z0-9]+")


@dataclass(frozen=True)
class LinkedEntity:
    """问题里链接到的一个图谱实体。"""

    name: str
    object_type: HealthObject
    confidence: float = 1.0
    matched_by: str = "exact"  # exact / alias / interpretation / anagram / fuzzy


class EntityLinker:
    """基于实体词典做确定性链接。

    索引在第一次链接时构建，之后只读；词典刷新后由调用方换一个新的 linker。
    """

    def __init__(self, dictionary: EntityDictionary) -> None:
        self._dictionary = dictionary
        self._type_of: dict[str, HealthObject] = {}
        self._anagram: dict[str, list[str]] = {}
        self._bigrams: dict[str, set[str]] = {}
        self._build_indexes()

    # ------------------------------------------------------------------ 对外
    def link(
        self,
        text: str,
        interpretation: Interpretation | None = None,
        *,
        max_entities: int = 3,
    ) -> list[LinkedEntity]:
        text = (text or "").strip()
        if not text:
            return []

        found: dict[str, LinkedEntity] = {}
        for match in self._dictionary.match(text):
            # 厂商名只用于「识别」，不参与子图召回（没有对应的图谱标签映射），
            # 让它占用 max_entities 名额会把真正要查的疾病/药品挤掉。
            if match.object_type is HealthObject.PRODUCER:
                continue
            candidate = LinkedEntity(
                name=match.name,
                object_type=match.object_type,
                confidence=1.0,
                matched_by="exact",
            )
            self._keep_best(found, candidate)

        # 理解阶段已经认定的主语，置信度直接沿用；它可能是别名解析出来的全名
        if interpretation is not None and interpretation.subject_name:
            self._keep_best(
                found,
                LinkedEntity(
                    name=interpretation.subject_name,
                    object_type=interpretation.subject_object
                    or HealthObject.DISEASE,
                    confidence=max(0.9, interpretation.confidence),
                    matched_by="interpretation",
                ),
            )

        if not found:
            for candidate in self._fuzzy_candidates(text):
                if candidate.object_type is HealthObject.PRODUCER:
                    continue
                self._keep_best(found, candidate)

        ordered = _drop_nested(found.values())
        ordered.sort(
            key=lambda item: (
                -item.confidence,
                OBJECT_PREFERENCE.get(item.object_type, 99),
                -len(item.name),
                item.name,
            )
        )
        return ordered[: max(1, max_entities)]

    # ------------------------------------------------------------------ 内部
    @staticmethod
    def _keep_best(found: dict[str, LinkedEntity], candidate: LinkedEntity) -> None:
        existing = found.get(candidate.name)
        if existing is None:
            found[candidate.name] = candidate
            return

        # 同名不同类：优先按「用户感受」取向，而不是先到先得
        candidate_rank = (
            -candidate.confidence,
            OBJECT_PREFERENCE.get(candidate.object_type, 99),
        )
        existing_rank = (
            -existing.confidence,
            OBJECT_PREFERENCE.get(existing.object_type, 99),
        )
        if candidate_rank < existing_rank:
            found[candidate.name] = candidate

    def _build_indexes(self) -> None:
        for object_type, names in self._dictionary.names_by_object.items():
            for name in names:
                if len(name) < MIN_FUZZY_LENGTH or len(name) > MAX_FUZZY_LENGTH:
                    continue
                self._type_of.setdefault(name, object_type)
                self._anagram.setdefault("".join(sorted(name)), []).append(name)
                for gram in _bigrams(name):
                    self._bigrams.setdefault(gram, set()).add(name)

    def _fuzzy_candidates(self, text: str) -> list[LinkedEntity]:
        """同字异序优先，其次错字/多字。只在精确命中为零时调用。"""
        best: dict[str, LinkedEntity] = {}

        for window in _windows(text):
            # 1) 同字异序：词组相同、顺序不同，中文口语里很常见
            for name in self._anagram.get("".join(sorted(window)), ()):
                if name == window:
                    continue
                self._keep_best(
                    best,
                    LinkedEntity(
                        name=name,
                        object_type=self._type_of.get(name, HealthObject.DISEASE),
                        confidence=0.82,
                        matched_by="anagram",
                    ),
                )

            # 2) 错字/多字：字二元组 Dice，必须同时满足长度接近与相似度门槛
            for name in self._bigram_candidates(window):
                if abs(len(name) - len(window)) > 1:
                    continue
                dice = _dice(window, name)
                if dice < MIN_FUZZY_DICE:
                    continue
                self._keep_best(
                    best,
                    LinkedEntity(
                        name=name,
                        object_type=self._type_of.get(name, HealthObject.DISEASE),
                        confidence=min(0.90, 0.55 + 0.35 * dice),
                        matched_by="fuzzy",
                    ),
                )

        # 同一个实体只留置信度最高的那条，且最多补两个，避免模糊匹配喧宾夺主
        ordered = sorted(best.values(), key=lambda item: (-item.confidence, -len(item.name)))
        return ordered[:2]

    def _bigram_candidates(self, window: str) -> set[str]:
        """用倒排索引把候选压到「至少共享一个二元组」的少量名字。"""
        candidates: set[str] = set()
        for gram in _bigrams(window):
            candidates.update(self._bigrams.get(gram, ()))
        return candidates


def _drop_nested(entities) -> list[LinkedEntity]:
    """去掉被更长实体包含的短实体。

    中文里「高血压」天然包含「血压」，词典两次都会命中。短的那个不是用户
    另提的一个对象，留着只会让子图召回多出一个无关种子。
    """
    items = list(entities)
    names = {item.name for item in items}
    if len(names) < 2:
        return items
    return [
        item
        for item in items
        if not any(
            item.name != other.name and item.name in other.name and len(item.name) < len(other.name)
            for other in items
        )
    ]


def _windows(text: str) -> list[str]:
    """把问题切成连续中文窗口，长度从长到短。

    不引第三方分词器：这里只需要「可能的实体片段」，窗口宁多勿漏；
    真正的筛选交给词典和相似度门槛。
    """
    windows: list[str] = []
    for run in _CHINESE_RUN.findall(text):
        for length in range(min(MAX_FUZZY_LENGTH, len(run)), MIN_FUZZY_LENGTH - 1, -1):
            for start in range(0, len(run) - length + 1):
                windows.append(run[start : start + length])
    return windows


def _bigrams(text: str) -> set[str]:
    return {text[index : index + 2] for index in range(len(text) - 1)}


def _dice(left: str, right: str) -> float:
    left_grams, right_grams = _bigrams(left), _bigrams(right)
    if not left_grams or not right_grams:
        return 0.0
    return 2 * len(left_grams & right_grams) / (len(left_grams) + len(right_grams))
