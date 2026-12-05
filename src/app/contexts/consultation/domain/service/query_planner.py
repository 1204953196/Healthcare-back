"""领域服务：把「用户问的话」改写成「检索要用的串」。

RAG 里检索质量有一半决定在提问这一侧。用户写的是人话——
「感冒了平时该注意点啥？」，而知识库里写的是陈述句——
「普通感冒应注意休息、多饮水」。直接拿原问题去做向量检索，
口语助词会把语义重心带偏；补上实体名和意图词之后，召回明显更稳。

这里做的是**确定性改写**，不调大模型：
    1. 去掉口语外壳（请问 / 有什么 / 吗 / 呢 …）
    2. 拼上识别到的实体名
    3. 拼上该问答类型的同义意图词（症状 / 临床表现 / 表现为）
    4. 抽出实体与意图词作为词法校验项

为什么不用 HyDE（先让模型编一段假答案再检索）？多一次模型调用就多 2 秒和
一个失败点，而本系统的知识域是收敛的（18 类固定问答 + 文献），
确定性改写已经够用。真需要再上，把它做成 RetrieverPort 的装饰器即可，
不影响上层。
"""

from __future__ import annotations

from app.contexts.consultation.domain.model.interpretation import Interpretation
from app.contexts.consultation.domain.model.qa_type import QaType
from app.contexts.consultation.domain.model.question import Question
from app.contexts.consultation.domain.model.retrieval import RetrievalQuery
from app.contexts.consultation.domain.service.conversation_memory import split_anchor
from app.contexts.consultation.domain.service.intent_rules import population_terms

# 口语外壳。顺序有意义：长的先删，否则「有什么」会被「什么」吃掉一半
FILLER_PHRASES: tuple[str, ...] = (
    "我想知道",
    "我想问一下",
    "我想问",
    "想问一下",
    "请问一下",
    "请问",
    "帮我查一下",
    "帮我查",
    "麻烦问一下",
    "有什么",
    "是什么",
    "有哪些",
    "怎么样",
    "怎么办",
    "怎么",
    "如何",
    "能不能",
    "可不可以",
    "可以吗",
    "需要",
)

# 只留语气、不带信息的尾字
FILLER_CHARS = "吗呢吧啊呀哦嘛哈?"

# 每类问答的检索同义词。知识库里的表述和用户问法常常对不上，
# 补上这些词等于给检索加了「同义词表」，比调 top_k 有效得多。
INTENT_TERMS: dict[QaType, tuple[str, ...]] = {
    QaType.DISEASE_SYMPTOM: ("症状", "临床表现", "表现为"),
    QaType.SYMPTOM_TO_DISEASE: ("可能疾病", "相关疾病", "病因"),
    # 处理建议的检索词：语料里写的是「护理」「注意事项」「如何缓解」，
    # 补这些词能让「怎么办」这类口语问法召回到更贴题的段落。
    QaType.SYMPTOM_ADVICE: ("注意事项", "护理", "缓解", "就诊"),
    QaType.DISEASE_CAUSE: ("病因", "原因", "发病机制"),
    QaType.DISEASE_PREVENT: ("预防", "预防措施"),
    QaType.DISEASE_CURE_WAY: ("治疗", "治疗方式", "疗法"),
    QaType.DISEASE_CURE_LASTTIME: ("治疗周期", "疗程", "恢复时间"),
    QaType.DISEASE_CURE_PROB: ("治愈", "预后", "治愈率"),
    QaType.DISEASE_EASY_GET: ("易感人群", "高发人群", "危险因素"),
    QaType.DISEASE_DESC: ("概述", "定义", "简介"),
    QaType.DISEASE_ACOMPANY: ("并发症", "合并症"),
    QaType.DISEASE_DO_EAT: ("宜吃", "饮食", "食疗"),
    QaType.DISEASE_NO_EAT: ("忌口", "饮食禁忌", "不能吃"),
    QaType.FOOD_RECOMMEND_DISEASE: ("适宜人群", "功效", "食疗"),
    QaType.FOOD_LIMIT_DISEASE: ("禁忌", "不宜食用"),
    QaType.DISEASE_DRUG: ("用药", "药物", "常用药"),
    QaType.DRUG_TO_DISEASE: ("适应症", "主治", "用途"),
    QaType.DRUG_TO_PRODUCER: ("生产厂家", "厂商", "品牌", "批准文号"),
    QaType.DISEASE_CHECK: ("检查", "检验", "辅助检查"),
    QaType.CHECK_TO_DISEASE: ("检查意义", "适应症", "指标"),
    QaType.DISEASE_DEPARTMENT: ("就诊科室", "挂号科室"),
    QaType.DEPARTMENT_TO_DISEASE: ("常见疾病", "诊疗范围"),
    QaType.OPEN_QUESTION: ("注意事项", "护理", "健康指导"),
    QaType.UNKNOWN: (),
}

# 单字助词在中文里几乎不携带检索信息，留着只会污染字面匹配
STOP_CHARS = "的了和是与及或在有对把被就都也还很太更最请问吗呢吧啊呀哦嘛哈"

# 清洗后至少要剩这么多个「实字」才算有效检索串。
# 低于这个数说明口语外壳被删得连意思都不剩了（例如「这是怎么啦」→「这啦」），
# 拿它去检索只会召回到噪声，此时退回原句更安全。
MIN_QUERY_CHARS = 2
# 清洗后剩下的实字不足原句的一半，同样判定为「删过头」。
# 口语外壳一般占不到半句；占到了说明删掉的其实是内容而不是外壳。
MIN_KEEP_RATIO = 0.5


class QueryPlanner:
    """问题 → 检索请求。无状态，可放心复用。"""

    def plan(
        self,
        question: Question,
        interpretation: Interpretation | None,
        *,
        top_k: int,
        min_score: float | None = None,
    ) -> RetrievalQuery:
        original = question.text
        # 多轮问句是「上一轮主题 + 本轮追问」。上一轮的实体名已经由理解阶段放进
        # subject_name，这里只需本轮内容——把整段（含上一轮的意图词）送进向量检索，
        # 会让「孕妇能吃杏仁吗」召回上一轮高血压的文献。
        _, current = split_anchor(original)
        cleaned = self._strip_filler(current)
        if _is_over_stripped(current, cleaned):
            # 清洗过头的兜底：删词规则是给「口语外壳」准备的，
            # 碰上「这是怎么啦」这类几乎没有实义的句子会把内容一起删掉。
            # 检索宁可多带几个语气词，也不能拿一个空壳去查。
            cleaned = _strip_punctuation(current) or cleaned

        entity = (interpretation.subject_name if interpretation else "") or ""
        intent_terms = INTENT_TERMS.get(
            interpretation.qa_type if interpretation else QaType.UNKNOWN, ()
        )
        populations = population_terms(current)

        # 装配顺序即重要性：实体、人群、意图词，最后是清洗后的本轮原话。
        # 向量模型对长串不敏感，但重排和日志都能从固定顺序里受益。
        parts = [entity, " ".join(populations), " ".join(intent_terms), cleaned]
        text = " ".join(part for part in parts if part).strip()

        terms = tuple(dict.fromkeys(t for t in (entity, *populations, *intent_terms) if t))
        return RetrievalQuery(
            text=text or original,
            original=original,
            top_k=top_k,
            min_score=min_score,
            terms=terms,
        )

    # ------------------------------------------------------------------ 内部
    @staticmethod
    def _strip_filler(text: str) -> str:
        cleaned = text or ""
        for phrase in FILLER_PHRASES:
            cleaned = cleaned.replace(phrase, "")

        cleaned = _strip_punctuation(cleaned)
        cleaned = "".join(ch for ch in cleaned if ch not in STOP_CHARS)
        return " ".join(cleaned.split())


def _strip_punctuation(text: str) -> str:
    """问号、感叹号、逗号在检索里没有意义，全角半角都换成空格。"""
    cleaned = text or ""
    for char in "？！?！，,。；;：:":
        cleaned = cleaned.replace(char, " ")
    return " ".join(cleaned.split())


def _info_chars(text: str) -> int:
    """数「实字」：空白和标点不算，用来判断清洗后还剩多少信息。"""
    return sum(1 for ch in (text or "") if not ch.isspace() and not _is_punctuation(ch))


def _is_over_stripped(original: str, cleaned: str) -> bool:
    """清洗是不是把内容也删掉了。

    两道判据：剩得太少（不足 2 个实字），或剩不到原句实字的一半。
    都只针对「几乎没有实义的句子」，正常问句的外壳占比远不到一半。
    """
    kept = _info_chars(cleaned)
    if kept < MIN_QUERY_CHARS:
        return True
    return kept < _info_chars(original) * MIN_KEEP_RATIO


def _is_punctuation(ch: str) -> bool:
    return ch in "？！?！，,。；;：:、（）()「」《》…—~～"
