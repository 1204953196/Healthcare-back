"""实体词典——值对象。

图谱里有 2.7 万个实体名（疾病 8808、症状 5999、食品 4872 …）。
把名字和类别装进这个对象，问题理解就不用每次去查库。

匹配策略是最长优先：一句话里同时出现「感冒」和「感冒清热颗粒」时，
长的那个更可能是用户真正指的实体。
"""

from __future__ import annotations

from dataclasses import dataclass, field

from app.contexts.consultation.domain.model.qa_type import HealthObject

# 单字实体名噪音太大（比如症状里的「热」），一律不参与匹配
MIN_NAME_LENGTH = 2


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
        """
        exact: dict[HealthObject, list[str]] = {}
        matched: list[EntityMatch] = []

        for object_type, names in self.names_by_object.items():
            hits = [name for name in names if len(name) >= MIN_NAME_LENGTH and name in text]
            exact[object_type] = hits
            matched.extend(EntityMatch(name=name, object_type=object_type) for name in hits)

        # 简称只作为补充：句子里已经出现以它开头的全名时不再替换，
        # 否则「阿莫西林颗粒」会被同为 6 字的「阿莫西林胶囊」抢走。
        for object_type, aliases in self.aliases_by_object.items():
            longer = exact.get(object_type, [])
            for alias, canonical in aliases.items():
                if len(alias) < MIN_NAME_LENGTH or alias not in text:
                    continue
                if any(name.startswith(alias) for name in longer):
                    continue
                matched.append(EntityMatch(name=canonical, object_type=object_type))

        matched.sort(key=lambda item: item.length, reverse=True)
        return matched

    def best_for(self, object_type: HealthObject, text: str) -> EntityMatch | None:
        """在指定类别里取命中名字最长的那个。"""
        candidates = [item for item in self.match(text) if item.object_type is object_type]
        return candidates[0] if candidates else None
