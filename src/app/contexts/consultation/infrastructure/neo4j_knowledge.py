"""知识图谱适配器：把「想查什么」翻译成 Cypher。

这里是整个系统里唯一知道图谱长什么样的地方。图谱改了（加关系、改标签），
只动这个文件，领域和用例层都不用碰。

三类查询：
    疾病属性    疾病节点上直接有 desc / cause / prevent 等字段
    疾病 → 目标  疾病出发沿关系到症状、药品、食品、检查、并发症
    目标 → 疾病  反过来，从症状/药品/食品/检查反查疾病

全部只读（需求 13.2）。没有任何一条 Cypher 会写数据。
"""

from __future__ import annotations

import logging

from app.config import Neo4jConfig
from app.contexts.consultation.domain.model.evidence import Evidence, EvidenceBundle, EvidenceKind
from app.contexts.consultation.domain.model.interpretation import Interpretation
from app.contexts.consultation.domain.model.qa_type import QaType
from app.contexts.consultation.domain.port.health import DependencyStatus
from app.contexts.consultation.infrastructure.neo4j_client import Neo4jClient

logger = logging.getLogger(__name__)

# 单次最多返回多少条，防止一个热门症状挂出几百个疾病（NFR-PERF-03）
LIMIT = 30

# 文本类字段最多取这么多字，够回答问题了，避免把整段病因塞进响应
MAX_TEXT = 500

# 疾病节点上的属性 → 对应哪类问题
PROPERTY_FIELDS: dict[QaType, str] = {
    QaType.DISEASE_DESC: "desc",
    QaType.DISEASE_CAUSE: "cause",
    QaType.DISEASE_PREVENT: "prevent",
    QaType.DISEASE_CURE_LASTTIME: "cure_lasttime",
    QaType.DISEASE_CURE_WAY: "cure_way",
    QaType.DISEASE_CURE_PROB: "cure_prob",
    QaType.DISEASE_EASY_GET: "easy_get",
}

# 疾病 → 目标：关系名与目标标签
OUTGOING_RELATIONS: dict[QaType, tuple[str, str]] = {
    QaType.DISEASE_SYMPTOM: ("has_symptom", "Symptom"),
    QaType.DISEASE_DRUG: ("recommand_drug|command_drug", "Drug"),  # 推荐药和常用药都算
    QaType.DISEASE_DO_EAT: ("do_eat", "Food"),
    QaType.DISEASE_NO_EAT: ("no_eat", "Food"),
    QaType.DISEASE_CHECK: ("need_check", "Check"),
    QaType.DISEASE_DEPARTMENT: ("belongs_to", "Department"),
    QaType.DISEASE_ACOMPANY: ("acompany_with", "Disease"),
}

# 目标 → 疾病：反向关系（源始终是疾病）
INCOMING_RELATIONS: dict[QaType, tuple[str, str]] = {
    QaType.SYMPTOM_TO_DISEASE: ("has_symptom", "Symptom"),
    QaType.DRUG_TO_DISEASE: ("recommand_drug|command_drug", "Drug"),
    QaType.FOOD_RECOMMEND_DISEASE: ("do_eat", "Food"),
    QaType.FOOD_LIMIT_DISEASE: ("no_eat", "Food"),
    QaType.CHECK_TO_DISEASE: ("need_check", "Check"),
    QaType.DEPARTMENT_TO_DISEASE: ("belongs_to", "Department"),
}

# 药品 → 厂商：以 Drug 为起点的新查询形状（既不是疾病属性，也不是疾病的出入边）。
# 关系名以数据侧最终建成的为准（README 建议 produced_by）；若换名，只改这两个常量。
DRUG_PRODUCER_RELATION = "produced_by"
DRUG_PRODUCER_TARGET = "Producer"

# 属性名 → 给咨询人员看的字段名
FIELD_LABELS: dict[str, str] = {
    "desc": "疾病描述",
    "cause": "病因",
    "prevent": "预防措施",
    "cure_lasttime": "治疗周期",
    "cure_way": "治疗方式",
    "cure_prob": "治愈情况",
    "easy_get": "易感人群",
}


class Neo4jKnowledge:
    """KnowledgeGraphPort 的实现。"""

    name = "知识图谱(Neo4j)"

    def __init__(self, client: Neo4jClient, config: Neo4jConfig) -> None:
        self._client = client
        self._source = f"知识图谱/{config.database}"

    # ------------------------------------------------------------------ 探活
    def check(self) -> DependencyStatus:
        if not self._client.configured:
            return DependencyStatus(self.name, False, "未配置访问凭证")
        try:
            self._client.ping()
            return DependencyStatus(self.name, True)
        except Exception as exc:
            return DependencyStatus(self.name, False, f"查询失败：{type(exc).__name__}")

    # ------------------------------------------------------------------ 查询
    def query(self, interpretation: Interpretation) -> EvidenceBundle:
        qa_type = interpretation.qa_type
        name = interpretation.subject_name
        if not name:
            return EvidenceBundle()

        if qa_type in PROPERTY_FIELDS:
            return self._query_property(name, PROPERTY_FIELDS[qa_type])
        if qa_type in OUTGOING_RELATIONS:
            relation, target = OUTGOING_RELATIONS[qa_type]
            return self._query_outgoing(name, relation, target)
        if qa_type in INCOMING_RELATIONS:
            relation, source = INCOMING_RELATIONS[qa_type]
            return self._query_incoming(name, relation, source)
        if qa_type is QaType.DRUG_TO_PRODUCER:
            return self._query_drug_producer(name)

        logger.debug("暂不支持的问答类型：%s", qa_type)
        return EvidenceBundle()

    # -------------------------------------------------------------- 三种形状
    def _query_property(self, disease_name: str, field: str) -> EvidenceBundle:
        """疾病节点自带的属性，例如「高血压的病因」。"""
        row = self._client.single(
            "MATCH (d:Disease {name: $name}) RETURN d[$field] AS value",
            {"name": disease_name, "field": field},
        )
        value = row.get("value") if row else None
        text = self._flatten(value)
        if not text:
            return EvidenceBundle()

        return EvidenceBundle(
            items=[
                Evidence(
                    kind=EvidenceKind.GRAPH,
                    title=f"{disease_name} · {FIELD_LABELS.get(field, field)}",
                    summary=text[:MAX_TEXT],
                    source=self._source,
                )
            ]
        )

    def _query_outgoing(self, disease_name: str, relation: str, target_label: str) -> EvidenceBundle:
        """「高血压有哪些症状」——从疾病出发，要的是目标节点的名字。"""
        return self._collect(
            f"MATCH (d:Disease {{name: $name}})-[:{relation}]->(t:{target_label})",
            disease_name,
            relation,
            collect_field="t.name",
        )

    def _query_incoming(self, entity_name: str, relation: str, source_label: str) -> EvidenceBundle:
        """「咳嗽可能是什么疾病」——从症状/药品/食品/检查/科室反查，要的是疾病名。"""
        return self._collect(
            f"MATCH (d:Disease)-[:{relation}]->(t:{source_label} {{name: $name}})",
            entity_name,
            relation,
            collect_field="d.name",
        )

    def _query_drug_producer(self, drug_name: str) -> EvidenceBundle:
        """「阿苯达唑胶囊有哪些牌子」——从药品出发，要的是厂商名。"""
        return self._collect(
            f"MATCH (g:Drug {{name: $name}})-[:{DRUG_PRODUCER_RELATION}]->(t:{DRUG_PRODUCER_TARGET})",
            drug_name,
            DRUG_PRODUCER_RELATION,
            collect_field="t.name",
            source_var="g",
        )

    # ------------------------------------------------------------------ 工具
    def _collect(
        self,
        match_clause: str,
        name: str,
        relation_label: str,
        collect_field: str,
        *,
        source_var: str = "d",
    ) -> EvidenceBundle:
        """两个方向共用的一段：先收集去重后的名字，再切前 LIMIT 条。

        collect_field 是「答案取自哪个节点」——出边取目标、入边取疾病，
        这个参数搞错会答成主语自己，所以宁可显式写出来也不猜。
        source_var 是「起点节点的变量名」——疾病类查询用 d，药品→厂商用 g，
        WHERE 里的非空校验要跟着它走，否则会引用到不存在的变量。

        一次查询同时拿回「切出来的前几条」和「一共有多少条」，
        这样回答里的「另有 N 项未列出」才是真的，不用再跑第二趟。
        """
        row = self._client.single(
            f"{match_clause} "
            f"WHERE {source_var}.name IS NOT NULL AND t.name IS NOT NULL "
            f"WITH collect(DISTINCT {collect_field}) AS names "
            f"RETURN names[0..{LIMIT}] AS names, size(names) AS total",
            {"name": name},
        )
        if not row:
            return EvidenceBundle()

        names = [item for item in (row.get("names") or []) if item]
        items = [
            Evidence(
                kind=EvidenceKind.GRAPH,
                title=item,
                summary=relation_label,
                source=self._source,
            )
            for item in names
        ]
        return EvidenceBundle(items=items).with_total(row.get("total") or len(items))

    @staticmethod
    def _flatten(value) -> str:
        """图谱里的字段可能是字符串，也可能是字符串列表（如治疗方式）。"""
        if value is None:
            return ""
        if isinstance(value, (list, tuple)):
            return "、".join(str(item) for item in value if item)
        return str(value).strip()
