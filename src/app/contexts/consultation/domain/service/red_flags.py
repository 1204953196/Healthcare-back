"""就医提示（红旗）——一张可以逐条审校的小表。

为什么单独放一份：
    「多久不好就该看医生」属于医学共识，既不能让模型自由发挥，
    也没法从现有文献里抽（语料里根本没有口腔科内容）。做成显式表，
    至少能 review、能改、能测；藏在模板字符串里就等于没有。

边界（改之前先读）：
    - 只放「什么时候该就医」，不放药品、剂量、疗程、治愈率；
    - 时间阈值只用有共识的那一个（溃疡超过两周不愈合）；
    - 表里每句话都会直接呈现给用户，措辞要能经得起医生看。
"""

# 通用提醒：任何症状都适用，不含具体天数（不同疾病差别太大，编不得）
GENERAL_SEEK_CARE = (
    "如果很长时间不见好、反复发作，或者已经影响到吃饭喝水，建议尽早就医，别硬扛。"
)

# 具体症状的提醒：(必须同时出现的关键词, 更具体的那句话)。
# 按顺序匹配，先命中先用；关键词取症状名，不做模糊匹配，避免误伤别的部位。
SEEK_CARE_RULES: tuple[tuple[tuple[str, ...], str], ...] = (
    (
        ("口腔", "溃疡"),
        "如果溃疡超过两周还没愈合、同一处反复发作，或者疼得影响吃饭喝水，"
        "建议尽早就医。",
    ),
)

# 名字里出现这些词的疾病，属于「需要专科排查」的情况。
# 用途有两个：排序时放到清单末尾；回答里单独说明「列出来只是为了排除」。
# 这些词只用来做提示分组，不用于判断病情轻重——那是医生的事。
SERIOUS_NAME_HINTS: tuple[str, ...] = ("癌", "瘤", "白血病", "结核", "坏死", "白斑")


def seek_care_for(subject_name: str) -> str:
    """这个症状该配哪句就医提醒。命中规则就用更具体的那句，否则用通用句。"""
    name = subject_name or ""
    for keywords, sentence in SEEK_CARE_RULES:
        if all(word in name for word in keywords):
            return sentence
    return GENERAL_SEEK_CARE


def is_serious_name(name: str) -> bool:
    """疾病名是否属于「需要专科排查」的那一类。"""
    return any(hint in (name or "") for hint in SERIOUS_NAME_HINTS)
