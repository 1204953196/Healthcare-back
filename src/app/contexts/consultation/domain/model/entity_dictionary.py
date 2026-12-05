"""实体词典——值对象。

图谱里有 2.7 万个实体名（疾病 8808、症状 5999、食品 4872 …）。
把名字和类别装进这个对象，问题理解就不用每次去查库。

匹配策略是最长优先：一句话里同时出现「感冒」和「感冒清热颗粒」时，
长的那个更可能是用户真正指的实体。

除了原样匹配，还有一层「去程度副词」的兜底匹配：用户说不舒服时几乎不会
教科书式地念出症状名，而是「头很晕」「肚子有点疼」「最近特别累」——
副词插在症状名的两个字中间，原样子串匹配一定落空。实测「我今天头很晕」
因为匹配不到「头晕」，整句话被判成「没听懂」，检索串也退化成空串。
所以先按原句找一遍，再把程度副词去掉找一遍：只增加命中，不影响原有结果。
"""

from __future__ import annotations

from dataclasses import dataclass, field

from app.contexts.consultation.domain.model.qa_type import HealthObject

# 单字实体名噪音太大（比如症状里的「热」），一律不参与匹配
MIN_NAME_LENGTH = 2

# 口语里的程度副词 / 语气填充词。长词在前，避免「有一点」被「有点」拆掉一半。
# 只在兜底匹配时从**问句**里删掉，不改图谱名，也不影响原句的精确匹配；
# 「太阳穴」这类名字里本身带「太」的实体，靠第一遍精确匹配照常命中。
SOFT_WORDS: tuple[str, ...] = (
    "有一点",
    "非常",
    "特别",
    "十分",
    "极其",
    "相当",
    "比较",
    "稍微",
    "略微",
    "有点",
    "有些",
    "越来越",
    "一直",
    "总是",
    "经常",
    "老是",
    "反复",
    "很",
    "太",
    "挺",
    "蛮",
    "好",
    "超",
    "真",
    "更",
    "最",
    "特",
)


def soften(text: str) -> str:
    """去掉问句里的程度副词，让「头很晕」变成「头晕」。

    只做删除，不替换、不改顺序，所以删完还能原样子串匹配；
    删完太短（不足一个实体名）就原样返回，避免「好好」这类输入变成空串后
    让所有名字都"命中"。
    """
    softened = text or ""
    for word in SOFT_WORDS:
        if word in softened:
            softened = softened.replace(word, "")
    return softened if len(softened) >= MIN_NAME_LENGTH else text


@dataclass(frozen=True)
class EntityMatch:
    """一句话里命中的一个实体。"""

    name: str
    object_type: HealthObject

    @property
    def length(self) -> int:
        return len(self.name)


@dataclass(frozen=True)
class EntityDictionary:
    """实体名词典。

    aliases_by_object 存「简称 → 图谱里的全名」。图谱里只有「阿莫西林胶囊」，
    用户只会说「阿莫西林」；不带这层映射，最常用的说法会被判成「没听懂」。
    命中简称时仍然返回全名——后面的图谱查询只认节点名。
    """

    names_by_object: dict[HealthObject, tuple[str, ...]] = field(default_factory=dict)
    aliases_by_object: dict[HealthObject, dict[str, str]] = field(default_factory=dict)

    def __bool__(self) -> bool:
        return any(self.names_by_object.values())

    @property
    def size(self) -> int:
        return sum(len(names) for names in self.names_by_object.values())

    def match(self, text: str) -> list[EntityMatch]:
        """找出文本里出现的所有实体，按名字长度倒序。

        为什么不按类别优先级挑？因为「高血压有什么症状」里既有疾病也有症状，
        该选哪个要看用户问的是什么意图——那是分类器的活，词典只负责把候选都摆出来。

        两遍匹配：先原句，再「去掉程度副词」的句子。第二遍只补第一遍没找到的，
        所以「太阳穴疼」这种名字本身带副词字的情况也不会被削弱。
        """
        exact: dict[HealthObject, list[str]] = {}
        matched: list[EntityMatch] = []
        found: set[tuple[str, HealthObject]] = set()

        for object_type, names in self.names_by_object.items():
            hits = [name for name in names if len(name) >= MIN_NAME_LENGTH and name in text]
            exact[object_type] = hits
            for name in hits:
                matched.append(EntityMatch(name=name, object_type=object_type))
                found.add((name, object_type))

        softened = soften(text)
        if softened != text:
            for object_type, names in self.names_by_object.items():
                extra = [
                    name
                    for name in names
                    if len(name) >= MIN_NAME_LENGTH
                    and name not in exact[object_type]
                    and name in softened
                    and (name, object_type) not in found
                ]
                for name in extra:
                    matched.append(EntityMatch(name=name, object_type=object_type))
                    found.add((name, object_type))
                exact[object_type] = [*exact[object_type], *extra]

        # 简称只作为补充：句子里已经出现以它开头的全名时不再替换，
        # 否则「阿莫西林颗粒」会被同为 6 字的「阿莫西林胶囊」抢走。
        # 这里要跨类别检查：药品简称「冠心」不能因为「冠心病」是疾病就漏过，
        # 否则「冠心病怎么治」会额外认出一个药品「冠心丸」。
        longer_all = [name for names in exact.values() for name in names]
        for object_type, aliases in self.aliases_by_object.items():
            longer = exact.get(object_type, [])
            for alias, canonical in aliases.items():
                if len(alias) < MIN_NAME_LENGTH:
                    continue
                if alias not in text and alias not in softened:
                    continue
                if any(name.startswith(alias) for name in (*longer, *longer_all)):
                    continue
                matched.append(EntityMatch(name=canonical, object_type=object_type))

        matched.sort(key=lambda item: item.length, reverse=True)
        return matched

    def best_for(self, object_type: HealthObject, text: str) -> EntityMatch | None:
        """在指定类别里取命中名字最长的那个。"""
        candidates = [item for item in self.match(text) if item.object_type is object_type]
        return candidates[0] if candidates else None
