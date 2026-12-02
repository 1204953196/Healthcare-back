"""问题理解测试。

用的是「假词典」——几条真实图谱里的名字就够验证规则了，
不需要起 Neo4j。这正是把分类逻辑放进领域层换来的好处。
"""

from __future__ import annotations

import pytest

from app.contexts.consultation.domain.model.entity_dictionary import EntityDictionary
from app.contexts.consultation.domain.model.qa_type import HealthObject, QaType
from app.contexts.consultation.domain.model.question import Question
from app.contexts.consultation.domain.service.question_classifier import QuestionClassifier


class FakeDictionaryPort:
    def __init__(self, dictionary: EntityDictionary) -> None:
        self._dictionary = dictionary

    def load(self) -> EntityDictionary:
        return self._dictionary


DICTIONARY = EntityDictionary(
    names_by_object={
        HealthObject.DISEASE: ("感冒", "高血压", "高血压性肾病"),
        HealthObject.SYMPTOM: ("咳嗽", "头晕"),
        HealthObject.DRUG: ("阿莫西林",),
        HealthObject.FOOD: ("小米", "山药"),
        HealthObject.CHECK: ("血常规",),
    }
)


@pytest.fixture
def classify():
    classifier = QuestionClassifier(FakeDictionaryPort(DICTIONARY))
    return lambda text: classifier.classify(Question(text=text))


@pytest.mark.parametrize(
    ("text", "expected_type", "expected_subject"),
    [
        ("感冒有什么症状？", QaType.DISEASE_SYMPTOM, "感冒"),
        ("感冒不能吃什么", QaType.DISEASE_NO_EAT, "感冒"),
        ("感冒吃什么好", QaType.DISEASE_DO_EAT, "感冒"),
        ("感冒需要做什么检查", QaType.DISEASE_CHECK, "感冒"),
        ("高血压的病因是什么", QaType.DISEASE_CAUSE, "高血压"),
        ("高血压怎么预防", QaType.DISEASE_PREVENT, "高血压"),
        ("高血压要治疗多久", QaType.DISEASE_CURE_LASTTIME, "高血压"),
        ("高血压会有什么并发症", QaType.DISEASE_ACOMPANY, "高血压"),
    ],
)
def test_disease_intents(classify, text, expected_type, expected_subject):
    result = classify(text)

    assert result.qa_type is expected_type
    assert result.subject_name == expected_subject
    assert result.confidence == pytest.approx(1.0)


def test_drug_question_beats_eat_question(classify):
    """「吃什么药」里包含「吃什么」，判定顺序错了就会答成饮食。"""
    result = classify("感冒吃什么药")

    assert result.qa_type is QaType.DISEASE_DRUG
    assert result.subject_object is HealthObject.DISEASE


def test_symptom_only_defaults_to_reverse_lookup(classify):
    """业务规则 10.2：只给症状时，优先给「症状→疾病」。"""
    result = classify("咳嗽可能是什么疾病")

    assert result.qa_type is QaType.SYMPTOM_TO_DISEASE
    assert result.subject_name == "咳嗽"


def test_disease_only_defaults_to_description(classify):
    """业务规则 10.2：只给疾病名时，优先给描述。"""
    result = classify("高血压")

    assert result.qa_type is QaType.DISEASE_DESC
    assert result.confidence == pytest.approx(0.8)


def test_food_limit_detected(classify):
    result = classify("小米不能吃吗")

    assert result.qa_type is QaType.FOOD_LIMIT_DISEASE
    assert result.subject_object is HealthObject.FOOD


def test_food_without_negative_defaults_to_recommend(classify):
    result = classify("小米")

    assert result.qa_type is QaType.FOOD_RECOMMEND_DISEASE


def test_unknown_question_returns_unrecognized(classify):
    result = classify("今天天气怎么样")

    assert result.qa_type is QaType.UNKNOWN
    assert not result.is_actionable


def test_longest_entity_name_wins(classify):
    """「高血压性肾病」不能被截成「高血压」。"""
    result = classify("高血压性肾病有什么症状")

    assert result.subject_name == "高血压性肾病"


# ---------------------------------------------------------------- 同名歧义
DUPLICATED_DICTIONARY = EntityDictionary(
    names_by_object={
        # 图谱里「咳嗽」既是疾病也是症状，这是真实存在的情况
        HealthObject.DISEASE: ("咳嗽", "感冒"),
        HealthObject.SYMPTOM: ("咳嗽",),
    }
)


def _classify_with_duplicates(text: str):
    return QuestionClassifier(FakeDictionaryPort(DUPLICATED_DICTIONARY)).classify(Question(text=text))


def test_ambiguous_name_prefers_symptom_reading():
    """「咳嗽可能是什么病」不能被判成「咳嗽的疾病描述」。"""
    result = _classify_with_duplicates("咳嗽可能是什么疾病")

    assert result.subject_object is HealthObject.SYMPTOM
    assert result.qa_type is QaType.SYMPTOM_TO_DISEASE


def test_ambiguous_name_alone_still_means_symptom():
    result = _classify_with_duplicates("咳嗽")

    assert result.qa_type is QaType.SYMPTOM_TO_DISEASE
    assert result.subject_name == "咳嗽"


def test_disease_still_wins_when_it_is_the_only_match():
    result = _classify_with_duplicates("感冒有什么症状")

    assert result.subject_object is HealthObject.DISEASE
    assert result.qa_type is QaType.DISEASE_SYMPTOM


# ---------------------------------------------------------------- 多轮追问
FOLLOW_UP_DICTIONARY = EntityDictionary(
    names_by_object={HealthObject.DISEASE: ("高血压", "感冒")}
)


def _classify_follow_up(text: str):
    return QuestionClassifier(FakeDictionaryPort(FOLLOW_UP_DICTIONARY)).classify(Question(text=text))


@pytest.mark.parametrize(
    ("text", "expected"),
    [
        # 上一轮问「吃什么药」，这一轮问「能不能吃」：不能被上一轮的意图劫持成药品
        ("感冒吃什么药 那孕妇能吃吗", QaType.DISEASE_NO_EAT),
        # 上一轮问做法，这一轮问禁忌：同样以本轮为准
        ("高血压怎么预防 那还能吃盐吗", QaType.DISEASE_NO_EAT),
        # 上一轮问饮食，这一轮问注意什么：本轮的关键词命中建议类，落回「预防」字段
        ("高血压日常饮食要注意什么 那要注意什么", QaType.DISEASE_PREVENT),
    ],
)
def test_follow_up_intent_is_read_from_current_utterance(text, expected):
    """追问的意图以本轮为准，不是整句扫关键词（否则会被上一轮劫持）。"""
    assert _classify_follow_up(text).qa_type is expected


def test_follow_up_without_intent_inherits_previous_turn():
    """本轮没说想干什么时，沿袭上一轮的问法——这是「那孕妇呢」的语义。"""
    result = _classify_follow_up("高血压有什么症状 那孕妇呢")

    assert result.qa_type is QaType.DISEASE_SYMPTOM
    assert result.subject_name == "高血压"


@pytest.mark.parametrize(
    "text",
    ["那孕妇能吃吗？", "那还能吃盐吗", "可以吃鸡蛋么", "能吃水果吗"],
)
def test_eat_permission_is_understood(text):
    """「能不能吃」中间常夹着食物名，关键词枚举匹配不上，要靠疑问语气兜住。"""
    follow_up = f"高血压日常饮食要注意什么 {text}"
    assert _classify_follow_up(follow_up).qa_type is QaType.DISEASE_NO_EAT


def test_eat_choice_is_not_mistaken_for_permission():
    """「能吃什么」问的是可选范围，不能被「能吃」抢成忌口。"""
    assert _classify_follow_up("高血压能吃什么水果").qa_type is QaType.DISEASE_DO_EAT


def test_food_permission_maps_to_limit_relation():
    """「小米能吃吗」问的是这个食品能不能吃，答案是限制关系那一侧。"""
    result = QuestionClassifier(FakeDictionaryPort(DICTIONARY)).classify(
        Question(text="小米能吃吗")
    )

    assert result.subject_object is HealthObject.FOOD
    assert result.qa_type is QaType.FOOD_LIMIT_DISEASE


# ---------------------------------------------------------------- 建议类诉求
ADVICE_DICTIONARY = EntityDictionary(
    names_by_object={
        HealthObject.DISEASE: ("感冒",),
        HealthObject.SYMPTOM: ("失眠",),
        HealthObject.DRUG: ("阿莫西林胶囊",),
    }
)


def _classify_advice(text: str):
    return QuestionClassifier(FakeDictionaryPort(ADVICE_DICTIONARY)).classify(Question(text=text))


@pytest.mark.parametrize(
    "text",
    [
        "最近总是失眠，有什么办法改善",
        "失眠怎么调理",
    ],
)
def test_advice_on_symptom_goes_open(text):
    """症状没有对应字段，套 10.2 只会答成一串病名（FR-021 开放式问答）。"""
    result = _classify_advice(text)

    assert result.qa_type is QaType.OPEN_QUESTION
    assert not result.is_actionable


def test_advice_on_disease_uses_prevention_field():
    """疾病的日常注意落在图谱的「预防」字段上，比默认的「描述」贴题。"""
    assert _classify_advice("感冒了平时该注意点什么").qa_type is QaType.DISEASE_PREVENT


def test_explicit_intent_still_beats_advice():
    """「感冒吃什么好」虽然也含诉求词，但意图明确，仍走固定类型。"""
    assert _classify_advice("感冒吃什么好").qa_type is QaType.DISEASE_DO_EAT
    assert _classify_advice("感冒怎么预防").qa_type is QaType.DISEASE_PREVENT


def test_advice_in_previous_turn_does_not_leak():
    """多轮追问会把上一轮主题句拼在前面（空格分隔），不能算到这一轮头上。"""
    assert _classify_advice("失眠有什么办法改善 它是什么病").qa_type is QaType.SYMPTOM_TO_DISEASE


# ---------------------------------------------------------------- 剂型简称
ALIAS_DICTIONARY = EntityDictionary(
    names_by_object={HealthObject.DRUG: ("阿莫西林胶囊", "阿莫西林颗粒")},
    aliases_by_object={HealthObject.DRUG: {"阿莫西林": "阿莫西林胶囊"}},
)


def _classify_alias(text: str):
    return QuestionClassifier(FakeDictionaryPort(ALIAS_DICTIONARY)).classify(Question(text=text))


def test_drug_short_name_resolves_to_full_name():
    """用户只说主成分，图谱里只有剂型全名。"""
    result = _classify_alias("阿莫西林治什么病")

    assert result.subject_object is HealthObject.DRUG
    assert result.subject_name == "阿莫西林胶囊"
    assert result.qa_type is QaType.DRUG_TO_DISEASE


def test_full_name_is_not_hijacked_by_alias():
    """说了「颗粒」就不能答成「胶囊」——同名同长度，靠这层保护区分。"""
    result = _classify_alias("阿莫西林颗粒治什么病")

    assert result.subject_name == "阿莫西林颗粒"


def test_dose_form_alias_derivation():
    """简称表由图谱里的全名反推，同名剂型取最短的一条作代表。"""
    from app.contexts.consultation.infrastructure.neo4j_dictionary import _dose_form_aliases

    aliases = _dose_form_aliases(
        ("阿莫西林胶囊", "阿莫西林颗粒", "阿莫西林克拉维酸钾分散片", "维生素C")
    )

    assert aliases["阿莫西林"] in {"阿莫西林胶囊", "阿莫西林颗粒"}
    assert aliases["阿莫西林克拉维酸钾"] == "阿莫西林克拉维酸钾分散片"
    # 剥完还是图谱里已有的名字，说明本来就是全名，不该再建映射
    assert "维生素C" not in aliases

