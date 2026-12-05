"""知识图谱召回适配器：从问题实体出发，召回一片有界子图。

这是「双路召回」里的第二路。和 neo4j_knowledge.py 的分工要说清楚：

    neo4j_knowledge.query()  已知「问谁、问什么」→ 查那个字段/那条关系（精确答案）
    Neo4jGraphRecall.recall() 只知道「问题里可能提到谁」→ 围绕实体召回邻居，
                             再按问题意图给关系打分，只留最相关的一小撮

为什么要单独一层？因为图谱是「标准名 + 固定关系」的世界，用户说的是人话：
「血压高」在图谱里是症状而不是高血压、「心肌肥厚怎么治」问的不是病名清单。
如果只有精确查询，这些问题要么查错、要么查空。召回层负责把「可能的实体」
和「可能相关的关系」都摆出来，再由打分和门槛收敛。

四条硬约束：

1. **只读。** 所有 Cypher 都是 MATCH / RETURN，没有写操作（需求 13.2）。
2. **有界。** 种子数、每类关系条数、总条数、跳数全部有上限，
   热门实体挂上千个药时也不会把上下文撑爆。
3. **按意图收敛。** 不是把邻居全倒出来，而是只取与当前问法匹配的关系：
   问症状取 has_symptom、问用药取药品关系、问关系走两跳路径。
4. **永不抛异常。** 失败写进 GraphRecallTrace.degraded / reason，
   由上层决定「降级作答」还是「只用向量召回」。
"""

from __future__ import annotations

import logging
import time

from app.config import RagConfig
from app.contexts.consultation.domain.model.evidence import Evidence, EvidenceKind
from app.contexts.consultation.domain.model.graph_recall import (
    GraphRecallItem,
    GraphRecallResult,
    GraphRecallTrace,
)
from app.contexts.consultation.domain.model.interpretation import Interpretation
from app.contexts.consultation.domain.model.qa_type import HealthObject, QaType
from app.contexts.consultation.domain.model.question import Question
from app.contexts.consultation.domain.port.entity_dictionary import EntityDictionaryPort
from app.contexts.consultation.domain.service.entity_linker import EntityLinker, LinkedEntity
from app.contexts.consultation.infrastructure.neo4j_client import Neo4jClient

logger = logging.getLogger(__name__)

# 领域对象 → 图谱标签。只允许这张表里的值拼进 Cypher，用户输入永远走参数。
LABELS: dict[HealthObject, str] = {
    HealthObject.DISEASE: "Disease",
    HealthObject.SYMPTOM: "Symptom",
    HealthObject.DRUG: "Drug",
    HealthObject.FOOD: "Food",
    HealthObject.CHECK: "Check",
    HealthObject.DEPARTMENT: "Department",
}

# 关系名 → 给人看的中文。未知关系原样展示，不因为加了新关系就崩。
RELATION_LABELS: dict[str, str] = {
    "has_symptom": "症状",
    "recommand_drug": "推荐药品",
    "command_drug": "常用药品",
    "do_eat": "宜吃",
    "no_eat": "忌吃",
    "recommand_eat": "推荐食谱",
    "need_check": "检查项目",
    "belongs_to": "就诊科室",
    "acompany_with": "并发症",
    "drugs_of": "生产厂商",
}

# 关系的「信息量」权重：药品/症状/检查是硬事实，科室/食谱相对宽泛
RELATION_WEIGHTS: dict[str, float] = {
    "has_symptom": 0.95,
    "recommand_drug": 1.0,
    "command_drug": 0.95,
    "do_eat": 0.85,
    "no_eat": 0.9,
    "recommand_eat": 0.8,
    "need_check": 0.9,
    "belongs_to": 0.7,
    "acompany_with": 0.9,
    "drugs_of": 1.0,
}

# 有明确方向的关系：疾病→症状、疾病→药品、药品→厂商…
# 反方向取回来的多半是另一件事（例如从症状反向拿 has_symptom 没有语义），
# 与其给它降权，不如直接丢掉。acompany_with 是弱对称关系，不在此列。
DIRECTIONAL_RELATIONS: frozenset[str] = frozenset(
    {
        "has_symptom",
        "recommand_drug",
        "command_drug",
        "do_eat",
        "no_eat",
        "recommand_eat",
        "need_check",
        "belongs_to",
        "drugs_of",
    }
)

# 每类问答关心哪些关系。顺序即优先级，第一个权重最高。
RELATION_PREFERENCES: dict[QaType, tuple[str, ...]] = {
    QaType.DISEASE_SYMPTOM: ("has_symptom",),
    QaType.SYMPTOM_TO_DISEASE: ("has_symptom",),
    QaType.DISEASE_DRUG: ("recommand_drug", "command_drug"),
    QaType.DRUG_TO_DISEASE: ("recommand_drug", "command_drug"),
    QaType.DRUG_TO_PRODUCER: ("drugs_of",),
    QaType.DISEASE_DO_EAT: ("do_eat", "recommand_eat"),
    QaType.DISEASE_NO_EAT: ("no_eat",),
    QaType.FOOD_RECOMMEND_DISEASE: ("do_eat", "recommand_eat"),
    QaType.FOOD_LIMIT_DISEASE: ("no_eat",),
    QaType.DISEASE_CHECK: ("need_check",),
    QaType.CHECK_TO_DISEASE: ("need_check",),
    QaType.DISEASE_DEPARTMENT: ("belongs_to",),
    QaType.DEPARTMENT_TO_DISEASE: ("belongs_to",),
    QaType.DISEASE_ACOMPANY: ("acompany_with",),
}

# 这些问法的答案在「关系的终点」，也就是要从实体反向找回疾病：
# 症状/药品/食品/检查/科室 → 疾病。方向判断只用它，不用来回猜。
INCOMING_INTENTS: frozenset[QaType] = frozenset(
    {
        QaType.SYMPTOM_TO_DISEASE,
        QaType.DRUG_TO_DISEASE,
        QaType.FOOD_RECOMMEND_DISEASE,
        QaType.FOOD_LIMIT_DISEASE,
        QaType.CHECK_TO_DISEASE,
        QaType.DEPARTMENT_TO_DISEASE,
    }
)

# 关系型问题：「A 和 B 有什么关系 / 有什么区别 / 会同时出现吗」
RELATION_QUESTION_HINTS: tuple[str, ...] = (
    "关系",
    "关联",
    "联系",
    "区别",
    "同时",
    "合并",
    "并发",
    "一起",
)

# 「饮食/吃什么」这类开放问法，即使没有固定问法，也可以召回食物关系
DIET_HINTS: tuple[str, ...] = ("吃", "饮食", "食物", "忌口", "食谱", "营养")


class Neo4jGraphRecall:
    """GraphRecallPort 的实现。"""

    name = "知识图谱召回(Neo4j)"

    def __init__(
        self,
        client: Neo4jClient,
        dictionaries: EntityDictionaryPort,
        config: RagConfig,
        *,
        source: str = "知识图谱",
    ) -> None:
        self._client = client
        self._dictionaries = dictionaries
        self._config = config
        self._source = source
        self._dictionary = None
        self._linker: EntityLinker | None = None

    # ------------------------------------------------------------------ 预热
    def warmup(self) -> None:
        """预热实体链接器。

        EntityLinker 第一次构造时要把 2.9 万个实体名建成索引（实测 ~190ms），
        这段开销挂在「进程启动后第一个图谱召回」上。挪到启动预热里做掉，
        首个问题的召回就和其他请求一样快。
        """
        try:
            dictionary = self._dictionaries.load()
            if dictionary and self._linker is None:
                self._linker = EntityLinker(dictionary)
                self._dictionary = dictionary
            self._client.ping()
        except Exception:
            logger.warning("图谱召回预热失败，首个问题会稍慢（不影响作答）", exc_info=True)

    # ------------------------------------------------------------------ 入口
    def recall(
        self,
        question: Question,
        interpretation: Interpretation | None,
    ) -> GraphRecallResult:
        started = time.perf_counter()
        text = (question.asked or question.text or "").strip()
        if not text:
            return _result([], GraphRecallTrace(executed=True, reason="问题为空"))

        try:
            dictionary = self._dictionaries.load()
            if not dictionary:
                return _result(
                    [], GraphRecallTrace(executed=True, reason="实体词典为空，无法链接图谱实体")
                )
            if dictionary is not self._dictionary:
                self._dictionary = dictionary
                self._linker = EntityLinker(dictionary)

            entities = self._linker.link(
                text,
                interpretation,
                max_entities=self._config.graph_recall_max_entities,
            )
            if not entities:
                return _result(
                    [],
                    GraphRecallTrace(
                        executed=True,
                        reason="未从问题中链接到图谱实体",
                        elapsed_ms=_elapsed_ms(started),
                    ),
                )

            generated: list[GraphRecallItem] = []
            modes: list[str] = []

            # 关系型问题（两个实体 + 「有什么关系」）先走路径，这是普通邻居查询
            # 拿不到的信息：A—关系—B 本身就是用户要的答案。
            if len(entities) >= 2 and _asks_relation(text):
                path_items = self._recall_path(entities[:2], text)
                if path_items:
                    generated.extend(path_items)
                    modes.append("path")

            for entity in entities:
                items = self._recall_neighbors(entity, interpretation, text)
                if items:
                    generated.extend(items)
                    modes.append("subgraph")

            generated = _dedupe(generated)
            kept = [
                item
                for item in generated
                if item.score >= self._config.graph_recall_min_score
            ]
            kept.sort(key=lambda item: (-item.score, item.hops, item.target))
            kept = kept[: self._config.graph_recall_max_items]

            reason = "" if kept else "实体已链接，但没有与当前问法匹配的图谱关系"
            trace = GraphRecallTrace(
                executed=True,
                reason=reason,
                entities=tuple(entity.name for entity in entities),
                candidates=len(generated),
                elapsed_ms=_elapsed_ms(started),
                degraded=False,
                mode="+".join(dict.fromkeys(modes)) or "none",
                hops=max((item.hops for item in kept), default=0),
            )
            return GraphRecallResult(items=tuple(kept), trace=trace)
        except Exception as exc:
            logger.warning("图谱召回失败，本轮回退到向量召回：%s（%s）", text, exc, exc_info=True)
            return _result(
                [],
                GraphRecallTrace(
                    executed=True,
                    reason=f"图谱召回不可用：{type(exc).__name__}",
                    elapsed_ms=_elapsed_ms(started),
                    degraded=True,
                ),
            )

    # ------------------------------------------------------------ 邻居子图
    def _recall_neighbors(
        self,
        entity: LinkedEntity,
        interpretation: Interpretation | None,
        text: str,
    ) -> list[GraphRecallItem]:
        label = LABELS.get(entity.object_type)
        if not label:
            return []

        qa_type = interpretation.qa_type if interpretation is not None else QaType.UNKNOWN
        preferences = _preferences(qa_type, text)
        if not preferences:
            return []

        per_relation = max(1, self._config.graph_recall_per_relation)
        outgoing = self._neighbors(entity, label, direction="out", limit=per_relation)
        incoming = self._neighbors(entity, label, direction="in", limit=per_relation)

        items: list[GraphRecallItem] = []
        expected_direction = "in" if qa_type in INCOMING_INTENTS else "out"
        for relation, names, direction in [*outgoing, *incoming]:
            if relation not in preferences:
                continue
            if relation in DIRECTIONAL_RELATIONS and direction != expected_direction:
                continue
            rank = preferences.index(relation)
            intent_score = 1.0 - 0.08 * rank
            direction_score = 1.0 if direction == expected_direction else 0.8
            weight = RELATION_WEIGHTS.get(relation, 0.7)
            score = (
                0.5 * intent_score
                + 0.3 * entity.confidence
                + 0.1 * direction_score
                + 0.1 * weight
            )
            for target in names[:per_relation]:
                if not target or target == entity.name:
                    continue
                items.append(
                    GraphRecallItem(
                        evidence=Evidence(
                            kind=EvidenceKind.GRAPH,
                            title=_title(entity.name, relation, target),
                            summary=relation,
                            source=self._source,
                            score=round(score, 4),
                            verified=True,
                        ),
                        subject=entity.name,
                        relation=relation,
                        target=target,
                        score=round(score, 4),
                        hops=1,
                    )
                )
        return items

    def _neighbors(
        self,
        entity: LinkedEntity,
        label: str,
        *,
        direction: str,
        limit: int,
    ) -> list[tuple[str, list[str], str]]:
        """按关系类型分组取邻居。每类关系单独截断，避免一种关系霸屏。

        label 来自 LABELS 常量表，relation 来自数据库返回，均不拼用户输入。
        """
        # limit 是内部整数（配置/常量），不是用户输入；Cypher 的列表切片
        # 不能可靠地吃参数，这里显式转 int 再拼，既安全又不会因驱动版本差异失败。
        slice_limit = max(1, int(limit))
        if direction == "out":
            cypher = (
                f"MATCH (a:{label} {{name: $name}})-[r]->(b) "
                "WHERE b.name IS NOT NULL "
                f"WITH type(r) AS rel, collect(DISTINCT b.name)[0..{slice_limit}] AS names "
                "RETURN rel, names"
            )
        else:
            cypher = (
                f"MATCH (a:{label} {{name: $name}})<-[r]-(b) "
                "WHERE b.name IS NOT NULL "
                f"WITH type(r) AS rel, collect(DISTINCT b.name)[0..{slice_limit}] AS names "
                "RETURN rel, names"
            )
        rows = self._client.run(cypher, {"name": entity.name, "limit": limit})
        return [
            (str(row.get("rel") or ""), [str(name) for name in row.get("names") or []], direction)
            for row in rows
            if row.get("rel")
        ]

    # ------------------------------------------------------------ 关系路径
    def _recall_path(self, entities: list[LinkedEntity], text: str) -> list[GraphRecallItem]:
        """两个实体之间的最短路径。这是「A 和 B 有什么关系」的直接答案。"""
        left, right = entities[0], entities[1]
        left_label, right_label = LABELS.get(left.object_type), LABELS.get(right.object_type)
        if not left_label or not right_label:
            return []

        depth = max(1, min(self._config.graph_recall_hops, 2))
        cypher = (
            f"MATCH (a:{left_label} {{name: $left}}), (b:{right_label} {{name: $right}}) "
            f"MATCH p = shortestPath((a)-[*..{depth}]-(b)) "
            "RETURN [n IN nodes(p) | n.name] AS names, "
            "[r IN relationships(p) | type(r)] AS rels "
            "LIMIT 3"
        )
        rows = self._client.run(cypher, {"left": left.name, "right": right.name})
        items: list[GraphRecallItem] = []
        for row in rows:
            names = [str(name) for name in row.get("names") or []]
            rels = [str(rel) for rel in row.get("rels") or []]
            if len(names) < 2 or len(rels) != len(names) - 1:
                continue
            hops = len(rels)
            score = round(max(0.6, 0.95 - 0.1 * (hops - 1)), 4)
            for index, relation in enumerate(rels):
                subject, target = names[index], names[index + 1]
                items.append(
                    GraphRecallItem(
                        evidence=Evidence(
                            kind=EvidenceKind.GRAPH,
                            title=_title(subject, relation, target),
                            summary=relation,
                            source=self._source,
                            score=score,
                            verified=True,
                        ),
                        subject=subject,
                        relation=relation,
                        target=target,
                        score=score,
                        hops=hops,
                    )
                )
        return items


# --------------------------------------------------------------------------- #
# 意图 → 关系
# --------------------------------------------------------------------------- #
def _preferences(qa_type: QaType, text: str) -> tuple[str, ...]:
    preferences = RELATION_PREFERENCES.get(qa_type)
    if preferences:
        return preferences

    # 开放式问题不硬猜关系；只有明确在问「吃/饮食」时，才召回食物关系
    if qa_type in {QaType.OPEN_QUESTION, QaType.UNKNOWN, QaType.DISEASE_PREVENT}:
        if any(hint in text for hint in DIET_HINTS):
            return ("do_eat", "no_eat", "recommand_eat")
    return ()


def _asks_relation(text: str) -> bool:
    return any(hint in text for hint in RELATION_QUESTION_HINTS)


def _title(subject: str, relation: str, target: str) -> str:
    return f"{subject} —{RELATION_LABELS.get(relation, relation)}→ {target}"


def _dedupe(items: list[GraphRecallItem]) -> list[GraphRecallItem]:
    """同一对实体、同一条关系只留分数最高的那条。"""
    best: dict[tuple[str, str, str], GraphRecallItem] = {}
    for item in items:
        existing = best.get(item.key)
        if existing is None or item.score > existing.score:
            best[item.key] = item
    return list(best.values())


def _result(items: list[GraphRecallItem], trace: GraphRecallTrace) -> GraphRecallResult:
    return GraphRecallResult(items=tuple(items), trace=trace)


def _elapsed_ms(started: float) -> int:
    return int((time.perf_counter() - started) * 1000)
