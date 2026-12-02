"""接地校验测试。

这层是「检索增强」不变成「检索装饰」的最后一道闸：
模型可以写得通顺，但不能写出依据里没有的编号和数字。
"""

from __future__ import annotations

from app.contexts.consultation.domain.service.grounding import GroundingChecker

CONTEXT = (
    "普通感冒诊治共识（第 3 页） 普通感冒多为自限性，注意休息、多饮水，一般 5~7 天可缓解。"
    "对乙酰氨基酚可用于退热，成人每次 0.5 克。"
)


def test_grounded_answer_passes():
    report = GroundingChecker().check("普通感冒多为自限性，注意休息、多饮水[1]。", CONTEXT, 1)

    assert report.verdict == "grounded"
    assert report.cited == (1,)
    assert report.needs_review is False


def test_invented_citation_is_caught():
    """写了 [5]，上下文只有 1 条——编号是编的，必须降级。"""
    report = GroundingChecker().check("注意休息、多饮水[5]。", CONTEXT, 1)

    assert report.verdict == "ungrounded"
    assert report.invalid == (5,)
    assert "不存在的资料编号" in report.notice()


def test_number_not_in_context_is_flagged():
    """剂量、概率这类数字必须能在依据里找到出处。"""
    report = GroundingChecker().check("成人每次服用 0.25 克[1]。", CONTEXT, 1)

    assert "0.25" in report.unsupported_numbers
    assert report.needs_review


def test_number_present_in_context_is_accepted():
    report = GroundingChecker().check("成人每次 0.5 克[1]。", CONTEXT, 1)

    assert report.unsupported_numbers == ()


def test_answer_far_from_context_is_ungrounded():
    """通篇和依据没有交集，大概率是模型自己发挥的。"""
    report = GroundingChecker().check("建议每天跑步五公里并配合力量训练。", CONTEXT, 1)

    assert report.verdict in {"weak", "ungrounded"}
    assert report.overlap < 0.2


def test_graph_only_context_does_not_judge_wording():
    """纯图谱依据只是实体名，拿字面重合去要求模型必然误报。"""
    report = GroundingChecker().check(
        "「感冒」常见症状是咳嗽、鼻塞，建议多休息。", "咳嗽 鼻塞", 2, strict=False
    )

    assert report.verdict == "grounded"


def test_graph_only_still_catches_unsupported_numbers():
    """但编造数值这件事，跟上下文长短无关，照样要抓。"""
    report = GroundingChecker().check("建议每日服用 3 次，每次 0.75 克。", "对乙酰氨基酚", 1, strict=False)

    assert report.verdict in {"weak", "ungrounded"}
    assert "0.75" in report.unsupported_numbers


def test_empty_answer_is_ungrounded():
    assert GroundingChecker().check("   ", CONTEXT, 1).verdict == "ungrounded"


def test_citation_index_is_not_mistaken_for_a_number():
    """回归：「见第 12 条资料[12]」里的 12 是编号，不是需要溯源的数据。"""
    context = "。".join(f"第{i}条依据内容" for i in range(1, 13))

    report = GroundingChecker().check("依据第 12 条资料[12]，注意休息。", context, 12)

    assert report.unsupported_numbers == ()
    assert report.invalid == ()
