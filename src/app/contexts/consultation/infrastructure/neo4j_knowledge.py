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
from app.contexts.consultation.domain.model.qa_type import QaType
from app.contexts.consultation.domain.port.health import DependencyStatus
from app.contexts.consultation.domain.service.red_flags import is_serious_name
from app.contexts.consultation.infrastructure.neo4j_client import Neo4jClient

logger = logging.getLogger(__name__)

# 单次最多返回多少条，防止一个热门症状挂出几百个疾病（NFR-PERF-03）
LIMIT = 30

# 文本类字段最多取这么多字，够回答问题了，避免把整段病因塞进响应
MAX_TEXT = 500

# 症状处理建议（「XX 了怎么办」）的组合作答上限。
# 这不是穷举清单，而是「先看这几个可能方向 + 该挂哪个科」的可读摘要，
# 所以比「症状→疾病」的 30 条更短：列 30 个病名对「怎么办」没有帮助。
SYMPTOM_ADVICE_DISEASES = 8
SYMPTOM_ADVICE_DEPARTMENTS = 4
# 候选池：先多取一些，再在 Python 里分「一般」和「需要专科排查」两组来挑，
# 否则按字母序截断会把需要排查的名字全挤掉，或者反过来霸屏。
SYMPTOM_ADVICE_CANDIDATES = 30
# 给「需要专科排查」的情况留几个名额：留出名额是为了不漏，但只留少量，
# 免得一句「口腔溃疡怎么办」被几个重症名淹没。
SYMPTOM_ADVICE_SERIOUS_SLOTS = 2
# 科室关系名与它在依据里的标记（作答层据此把「科室」和「疾病」分开陈述）
DEPARTMENT_RELATION = "belongs_to"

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

# 食品→疾病要同时回答「推荐（宜吃）」和「限制（忌吃）」两侧（TC-020 / FR-014/016）。
# 数据侧「疾病→可吃食品」有两条语义重叠的关系：do_eat（宜吃）与 recommand_eat
# （推荐食谱，约 4 万条边）。两边的答案合起来才是完整的推荐侧，同时补上 no_eat。
FOOD_RELATION_TYPES: tuple[str, ...] = ("do_eat", "recommand_eat", "no_eat")

# 关系 → 给咨询人员看的区分标签。答案正文按它把推荐与限制分开摆。
FOOD_RELATION_LABELS: dict[str, str] = {
    "do_eat": "宜吃",
    "recommand_eat": "推荐",
    "no_eat": "忌吃",
}

# 药品 → 厂商：以 Drug 为起点的新查询形状（既不是疾病属性，也不是疾病的出入边）。
# 关系名以数据侧实际建成的为准。本库是 drugs_of；参考文档里写的是 produced_by，
# 两个都兼容，换数据源时不用再改代码。
DRUG_PRODUCER_RELATION = "drugs_of|produced_by"
DRUG_PRODUCER_TARGET = "Producer"

# 疾病→用药的答案里，每个药最多补几个厂商。有的药挂了三十多个牌子，
# 全列出来会刷屏；取前几个代表，超出部分用「等 N 家」交代，正文可读、依据不失真。
MAX_PRODUCERS_PER_DRUG = 3

# 依据里的说明文字必须是人话。以前直接把 Cypher 的关系交替串当摘要写进去，
# 依据清单里显示「桑海（drugs_of|produced_by）」——咨询人员看不懂，模型也读不出
# 「这是厂商」。与 neo4j_graph_recall.RELATION_LABELS 的口径保持一致。
DRUG_PRODUCER_LABEL = "生产厂商"
DRUG_DISEASE_LABEL = "适应症"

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
        # 症状处理建议是组合作答（疾病 + 科室），既不是属性字段也不是单条关系
        if qa_type is QaType.SYMPTOM_ADVICE:
            return self._query_symptom_advice(name)
        # 食品→疾病要区分推荐/限制两侧，单一路径查不全（TC-020）
        if qa_type is QaType.FOOD_RECOMMEND_DISEASE:
            return self._query_food_disease(name)
        if qa_type in OUTGOING_RELATIONS:
            relation, target = OUTGOING_RELATIONS[qa_type]
            return self._query_outgoing(name, relation, target)
        # 药品反查疾病是「这药治什么」，依据里写「适应症」比写关系名有用得多
        if qa_type is QaType.DRUG_TO_DISEASE:
            relation, source = INCOMING_RELATIONS[qa_type]
            return self._query_incoming(
                name, relation, source, summary_label=DRUG_DISEASE_LABEL
            )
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

    def _query_outgoing(
        self, disease_name: str, relation: str, target_label: str, *, offset: int = 0, limit: int = LIMIT
    ) -> EvidenceBundle:
        """「高血压有哪些症状」——从疾病出发，要的是目标节点的名字。"""
        return self._collect(
            f"MATCH (d:Disease {{name: $name}})-[:{relation}]->(t:{target_label})",
            disease_name,
            relation,
            collect_field="t.name",
            offset=offset,
            limit=limit,
        )

    def _query_incoming(
        self,
        entity_name: str,
        relation: str,
        source_label: str,
        *,
        offset: int = 0,
        limit: int = LIMIT,
        summary_label: str = "",
    ) -> EvidenceBundle:
        """「咳嗽可能是什么疾病」——从症状/药品/食品/检查/科室反查，要的是疾病名。"""
        return self._collect(
            f"MATCH (d:Disease)-[:{relation}]->(t:{source_label} {{name: $name}})",
            entity_name,
            relation,
            collect_field="d.name",
            offset=offset,
            limit=limit,
            summary_label=summary_label,
        )

    def _query_symptom_advice(self, symptom_name: str) -> EvidenceBundle:
        """「口腔溃疡了怎么办」——症状的处理建议。

        图谱里没有「处理建议」这种关系，只能组合两段已有事实：

            症状 --has_symptom(入边)--> 疾病      可能是什么
            疾病 --belongs_to--> 科室            该挂哪个科

        两段都是只读查询，各有条数上限。给的是「可能方向 + 就诊指引」，
        既不是诊断结论，也不是穷举名单——所以 `total` 取实际条数，
        回答里不会出现「另有 N 项未列出」：把一句建议变成一份疾病清单，
        只会让用户以为我们把 38 个病名都当成了他的诊断。
        """
        diseases = _curate_diseases(
            self._query_incoming(
                symptom_name,
                "has_symptom",
                "Symptom",
                limit=SYMPTOM_ADVICE_CANDIDATES,
            ).items,
            limit=SYMPTOM_ADVICE_DISEASES,
            serious_slots=SYMPTOM_ADVICE_SERIOUS_SLOTS,
        )
        if not diseases:
            return EvidenceBundle()

        departments = self._query_departments(
            [item.title for item in diseases],
            limit=SYMPTOM_ADVICE_DEPARTMENTS,
        )
        items = [*diseases, *departments]
        return EvidenceBundle(items=items, total=len(items))

    def _query_departments(self, disease_names: list[str], *, limit: int) -> list[Evidence]:
        """一批疾病涉及的就诊科室：去重、按名排序、有上限。

        科室是辅助信息（「该挂哪个科」），命中多少都只取前几条；
        没有科室数据时返回空列表，不影响疾病清单照常作答。
        """
        if not disease_names:
            return []
        rows = self._client.run(
            "MATCH (d:Disease)-[:belongs_to]->(t:Department) "
            "WHERE d.name IN $names AND t.name IS NOT NULL "
            "RETURN DISTINCT t.name AS name ORDER BY name LIMIT $limit",
            {"names": disease_names, "limit": max(1, int(limit))},
        )
        return [
            Evidence(
                kind=EvidenceKind.GRAPH,
                title=str(row.get("name")),
                summary=DEPARTMENT_RELATION,
                source=self._source,
                verified=True,
            )
            for row in rows
            if row.get("name")
        ]

    def _query_food_disease(
        self, food_name: str, *, offset: int = 0, limit: int = LIMIT
    ) -> EvidenceBundle:
        """「苦瓜和哪些疾病有关」——食品反查疾病，并区分推荐/限制。

        同一种食品可能同时出现在「宜吃」和「忌吃」两侧（数据来源不同），
        这里按安全侧优先：只要有一侧标了忌吃，就按忌吃展示——医疗场景下
        宁可让人少吃，也不要给出「可以吃」的错误暗示。
        """
        start = max(0, int(offset))
        size = max(1, int(limit))
        relations = "|".join(FOOD_RELATION_TYPES)
        row = self._client.single(
            f"MATCH (d:Disease)-[r:{relations}]->(t:Food {{name: $name}}) "
            "WHERE d.name IS NOT NULL "
            "WITH DISTINCT d.name AS name, type(r) AS rel "
            "WITH name, collect(rel) AS rels "
            "WITH name, CASE "
            "WHEN 'no_eat' IN rels THEN 'no_eat' "
            "WHEN 'do_eat' IN rels THEN 'do_eat' "
            "ELSE 'recommand_eat' END AS rel "
            "ORDER BY name "
            "WITH collect({name: name, rel: rel}) AS rows "
            f"RETURN rows[{start}..{start + size}] AS rows, size(rows) AS total",
            {"name": food_name},
        )
        if not row:
            return EvidenceBundle()

        parsed = [_food_row(item) for item in (row.get("rows") or [])]
        # 同一疾病可能同时挂在推荐和限制两侧：按安全侧优先去重（忌吃 > 宜吃 > 推荐）。
        # Cypher 已做一次，这里再兜一层，适配器/替身不走 COUNT 时行为也一致。
        priority = {"no_eat": 0, "do_eat": 1, "recommand_eat": 2}
        best: dict[str, str] = {}
        for name, rel in parsed:
            if not name:
                continue
            if name not in best or priority.get(rel, 9) < priority.get(best[name], 9):
                best[name] = rel
        parsed = sorted(best.items())

        items = [
            Evidence(
                kind=EvidenceKind.GRAPH,
                title=name,
                summary=FOOD_RELATION_LABELS.get(rel, rel),
                source=self._source,
            )
            for name, rel in parsed
        ]
        total = row.get("total")
        return EvidenceBundle(items=items).with_total(
            int(total) if total is not None else len(items)
        )

    def _query_drug_producer(
        self, drug_name: str, *, offset: int = 0, limit: int = LIMIT
    ) -> EvidenceBundle:
        """「阿苯达唑胶囊有哪些牌子」——从药品出发，要的是厂商名。

        数据侧 `drugs_of` 边目前存在自指脏数据（厂商名与药品名完全相同），
        必须同时做两层过滤，否则会答出「某药由它自己生产」（TC-023 / P1-1）：
            1. Cypher 里 `t.name <> g.name`，把过滤下推到数据层；
            2. 结果里再剔除与主语同名的项，适配器/替身不走 Cypher 时也成立。
        """
        return self._collect(
            f"MATCH (g:Drug {{name: $name}})-[:{DRUG_PRODUCER_RELATION}]->(t:{DRUG_PRODUCER_TARGET})",
            drug_name,
            DRUG_PRODUCER_RELATION,
            collect_field="t.name",
            source_var="g",
            extra_where="AND t.name <> g.name",
            exclude_name=drug_name,
            offset=offset,
            limit=limit,
            summary_label=DRUG_PRODUCER_LABEL,
        )

    def producers_for_drugs(
        self, drug_names: list[str]
    ) -> dict[str, tuple[list[str], int]]:
        """批量取「药名 → 生产厂商」，供疾病→用药答案给每个药补厂商。

        与 _query_drug_producer 同一套数据口径：沿 drugs_of / produced_by 取 Producer，
        用 `p.name <> g.name` 挡掉自指脏边（厂商名与药名相同的坏数据）。
        一条 Cypher 取回整批，避免对 N 个药发 N 次网络往返。
        返回 {药名: (厂商名, 该药厂商总数)}；空输入或无命中返回 {}。
        """
        names = [n for n in dict.fromkeys(drug_names) if n]
        if not names:
            return {}
        rows = self._client.run(
            f"MATCH (g:Drug)-[:{DRUG_PRODUCER_RELATION}]->(p:{DRUG_PRODUCER_TARGET}) "
            "WHERE g.name IN $names AND p.name IS NOT NULL AND p.name <> g.name "
            "WITH g.name AS drug, p.name AS producer "
            "ORDER BY drug, producer "
            "WITH drug, collect(producer) AS lst "
            "RETURN drug, lst[0..$cap] AS producers, size(lst) AS total",
            {"names": names, "cap": MAX_PRODUCERS_PER_DRUG},
        )
        result: dict[str, tuple[list[str], int]] = {}
        for row in rows:
            drug = row.get("drug")
            producers = [x for x in (row.get("producers") or []) if x]
            if drug and producers:
                total = int(row.get("total") or len(producers))
                result[str(drug)] = (producers, total)
        return result

    def rank_diseases(self, candidates: list[str], qa_type: QaType) -> list[str]:
        """给候选疾病排序，供多步编排挑第二步要查的那个病。

        排序口径（三条，缺一不可）：
            1. 这一步要查的关系有几条——查得到才有意义。Reiter 综合征、Turcot 综合征
               的 do_eat / no_eat 都是 0 条，按名字排它们一定排最前，第二步必然查空；
            2. 这个病的资料全不全——关系总数越多，说明图谱里收录得越完整，
               拿它当例子比拿一个只有一条边的冷门病更站得住；
            3. 名字——定序用，同样的输入必须得到同样的顺序。

        qa_type 是第二步要查什么（宜吃 → do_eat，忌吃 → no_eat），
        关系名从 OUTGOING_RELATIONS 取，不在这里另写一套。
        """
        names = [n for n in dict.fromkeys(candidates) if n]
        if not names:
            return []
        relation = OUTGOING_RELATIONS.get(qa_type, ("do_eat", "Food"))[0]
        rows = self._client.run(
            "MATCH (d:Disease) WHERE d.name IN $names "
            "RETURN d.name AS name, "
            f"COUNT {{ (d)-[:{relation}]->() }} AS rel, "
            "COUNT { (d)--() } AS deg "
            "ORDER BY rel DESC, deg DESC, name ASC",
            {"names": names},
        )
        ranked = [str(row.get("name")) for row in rows if row.get("name")]
        found = set(ranked)
        # 图谱里没返回的候选（理论上不会有）排到最后，但一个都不能丢
        return [*ranked, *(name for name in names if name not in found)]

    def query_more(
        self, interpretation: Interpretation, *, offset: int = 0, limit: int = 100
    ) -> EvidenceBundle:
        """按同一意图继续翻页（「查看更多」）。

        只有列表型查询能翻页；疾病描述、病因这类单值属性没有「更多」可看，
        返回空 bundle。总数仍由 size(names) 给出，调用方不用再查一次。
        """
        qa_type = interpretation.qa_type
        start = max(0, int(offset))
        size = max(1, min(int(limit), 500))

        if qa_type in OUTGOING_RELATIONS:
            relation, target = OUTGOING_RELATIONS[qa_type]
            return self._query_outgoing(
                interpretation.subject_name, relation, target, offset=start, limit=size
            )
        if qa_type is QaType.SYMPTOM_ADVICE:
            # 处理建议默认只给前几条；「查看更多」展开的是疾病清单本身，
            # 科室是附属信息，不参与翻页。
            return self._query_incoming(
                interpretation.subject_name, "has_symptom", "Symptom", offset=start, limit=size
            )
        if qa_type is QaType.FOOD_RECOMMEND_DISEASE:
            return self._query_food_disease(
                interpretation.subject_name, offset=start, limit=size
            )
        if qa_type in INCOMING_RELATIONS:
            relation, source = INCOMING_RELATIONS[qa_type]
            label = DRUG_DISEASE_LABEL if qa_type is QaType.DRUG_TO_DISEASE else ""
            return self._query_incoming(
                interpretation.subject_name,
                relation,
                source,
                offset=start,
                limit=size,
                summary_label=label,
            )
        if qa_type is QaType.DRUG_TO_PRODUCER:
            return self._query_drug_producer(
                interpretation.subject_name, offset=start, limit=size
            )
        return EvidenceBundle()

    # ------------------------------------------------------------------ 工具
    def _collect(
        self,
        match_clause: str,
        name: str,
        relation_label: str,
        collect_field: str,
        *,
        source_var: str = "d",
        offset: int = 0,
        limit: int = LIMIT,
        extra_where: str = "",
        exclude_name: str = "",
        summary_label: str = "",
    ) -> EvidenceBundle:
        """两个方向共用的一段：先收集去重后的名字，再切分页。

        collect_field 是「答案取自哪个节点」——出边取目标、入边取疾病，
        这个参数搞错会答成主语自己，所以宁可显式写出来也不猜。
        source_var 是「起点节点的变量名」——疾病类查询用 d，药品→厂商用 g，
        WHERE 里的非空校验要跟着它走，否则会引用到不存在的变量。

        一次查询同时拿回「当前页」和「一共有多少条」，这样回答里的
        「另有 N 项未列出」和前端「查看更多」的剩余数才是真的，不用再跑第二趟。
        """
        start = max(0, int(offset))
        size = max(1, int(limit))
        where = f"WHERE {source_var}.name IS NOT NULL AND t.name IS NOT NULL"
        if extra_where:
            where = f"{where} {extra_where}"
        row = self._client.single(
            f"{match_clause} "
            f"{where} "
            # 先按名字排序再切片：Neo4j 的 collect 顺序不保证跨查询稳定，
            # 不排序的话「前 30 条」和「第 31 条起」可能对不上，翻页会重/漏。
            f"WITH DISTINCT {collect_field} AS name ORDER BY name "
            f"WITH collect(name) AS names "
            f"RETURN names[{start}..{start + size}] AS names, size(names) AS total",
            {"name": name},
        )
        if not row:
            return EvidenceBundle()

        raw_names = [item for item in (row.get("names") or []) if item]
        names = raw_names
        total = row.get("total")
        if exclude_name:
            # 第二层兜底：Cypher 已被替换（或测试替身不执行 WHERE）时，
            # 自指项仍不能出现在答案里。总数同步扣掉，避免「另有 N 项」算错。
            names = [item for item in raw_names if item != exclude_name]
            removed = len(raw_names) - len(names)
            if removed and total is not None:
                total = max(0, int(total) - removed)
        items = [
            Evidence(
                kind=EvidenceKind.GRAPH,
                title=item,
                summary=summary_label or relation_label,
                source=self._source,
            )
            for item in names
        ]
        return EvidenceBundle(items=items).with_total(total if total is not None else len(items))

    @staticmethod
    def _flatten(value) -> str:
        """图谱里的字段可能是字符串，也可能是字符串列表（如治疗方式）。"""
        if value is None:
            return ""
        if isinstance(value, (list, tuple)):
            return "、".join(str(item) for item in value if item)
        return str(value).strip()


def _curate_diseases(items: list[Evidence], *, limit: int, serious_slots: int) -> list[Evidence]:
    """从候选疾病里挑出「能读」的几个方向。

    没有就诊量/流行病学数据，所以不敢按「常见度」排序——那等于编数据。
    能做的只有两件有依据的事：
        1. 把需要专科排查的名字放到清单末尾，别让一句「怎么办」被重症名压住；
        2. 给它们留出固定名额，避免按字母序截断时整类消失（漏比乱更糟）。
    """
    normal = [item for item in items if not is_serious_name(item.title)]
    serious = [item for item in items if is_serious_name(item.title)]
    chosen = normal[: limit - min(serious_slots, len(serious))] + serious[:serious_slots]
    return chosen[:limit]


def _food_row(item) -> tuple[str, str]:
    """把食品→疾病查询返回的一行（{name, rel} / (name, rel)）解析成二元组。

    兼容两种返回形状：Neo4j 的 map 列表，以及测试替身的元组列表。
    """
    if isinstance(item, dict):
        return str(item.get("name") or ""), str(item.get("rel") or "")
    if isinstance(item, (list, tuple)) and len(item) >= 2:
        return str(item[0] or ""), str(item[1] or "")
    return "", ""
