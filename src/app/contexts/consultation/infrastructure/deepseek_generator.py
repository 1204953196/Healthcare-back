"""DeepSeek 生成适配器。

用的是 OpenAI 兼容接口，所以直接拿 openai SDK，不额外引框架。

约束写在提示词里，而不是靠事后删改：
    只能依据给定资料作答、不得引入资料外的数字与结论、资料不足要直说。
这既是需求 10.3「不应虚构」的落点，也是医疗类内容的安全底线。
"""

from __future__ import annotations

import logging

from app.config import LLMConfig
from app.contexts.consultation.domain.model.evidence import Evidence
from app.contexts.consultation.domain.model.question import Question

logger = logging.getLogger(__name__)

SYSTEM_PROMPT = """你是大健康企业的信息咨询助手，服务对象是内部咨询人员。

规则（必须遵守）：
1. 只能依据【参考资料】作答，不得补充资料以外的具体数字、剂量、诊断结论。
2. 资料不足时，直接说明「现有资料不足以回答」，不要猜测。
3. 你不是医生：不给诊断、不开处方、不判断病情轻重。涉及用药一律提示遵医嘱。
4. 用简明中文，200 字以内，分点列出更易读。
5. 不要在结尾重复免责声明，系统会统一附加。"""

USER_PROMPT = """场景：{scene}

问题：{question}

参考资料：
{references}

请依据上述资料回答。"""


class DeepSeekGenerator:
    name = "大模型(DeepSeek)"

    def __init__(self, config: LLMConfig, timeout: int = 20) -> None:
        self._config = config
        self._timeout = timeout
        self._client = None

    @property
    def configured(self) -> bool:
        return self._config.configured

    def generate(self, question: Question, evidences: list[Evidence], scene: str) -> str:
        if not evidences:
            # 没有依据就不该生成——那样只能靠模型记忆，正是我们要避免的
            raise ValueError("没有依据，拒绝生成")

        response = self._client_instance().chat.completions.create(
            model=self._config.model,
            messages=[
                {"role": "system", "content": SYSTEM_PROMPT},
                {
                    "role": "user",
                    "content": USER_PROMPT.format(
                        scene=scene,
                        question=question.text,
                        references=self._format_references(evidences),
                    ),
                },
            ],
            temperature=0.3,  # 医疗健康场景，稳定压过多样性
            max_tokens=600,
            timeout=self._timeout,
        )

        content = (response.choices[0].message.content or "").strip()
        if not content:
            raise ValueError("模型返回了空内容")
        return content

    # ------------------------------------------------------------------ 内部
    @staticmethod
    def _format_references(evidences: list[Evidence]) -> str:
        """把依据编成带编号的清单，模型能对着引用。"""
        lines = []
        for index, item in enumerate(evidences, start=1):
            body = item.summary or item.title
            lines.append(f"[{index}] {body}（来源：{item.source or item.title}）")
        return "\n".join(lines)

    def _client_instance(self):
        if self._client is None:
            from openai import OpenAI

            self._client = OpenAI(
                api_key=self._config.api_key,
                base_url=self._config.base_url,
                timeout=self._timeout,
            )
            logger.debug("DeepSeek 客户端已创建：%s / %s", self._config.base_url, self._config.model)
        return self._client
