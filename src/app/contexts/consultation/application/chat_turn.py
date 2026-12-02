"""用例：在会话里提一个问题，边生成边推送。

这是「智能问答助手」的主链路。改造前 AskQuestion 的流程是「算完再返回」，
一问一答、彼此无关；这里换成「先摆依据 → 边写边推 → 收尾落库」：

    start   立刻回执：本轮 id、序号、原问题（前端据此插一条空气泡）
    meta    检索完成：依据、引用编号、检索轨迹（前端先把「依据什么作答」摆出来）
    delta   正文片段（可能几十次）
    done    收尾：完整记录、可靠性、接地校验、会话状态

几个刻意的取舍：

**流式不走缓存。** 同一句话在不同上下文里的答案不同，按问题原文命中文档
等于把上一段对话的结论搬到这一段来，串味比慢一点严重得多。缓存只保留在
兼容用的单轮接口上。

**中断也要留痕。** 用户点「停止」、网络断掉，已经生成的内容仍然落库并标
interrupted——否则咨询人员会以为刚才那段回答凭空消失，而且它确实已经上屏了。

**落库失败不让流中断。** 回答已经推给用户了，记录可以补；和 AskQuestion 一致。
"""

from __future__ import annotations

import logging
import uuid
from dataclasses import dataclass, replace
from datetime import datetime
from typing import Iterator

from app.contexts.consultation.application.rag_pipeline import OPEN_SCENE, RagOutcome, RagPipeline
from app.contexts.consultation.domain.model.answer import Answer, AnswerStatus
from app.contexts.consultation.domain.model.conversation import Conversation
from app.contexts.consultation.domain.model.question import Question
from app.contexts.consultation.domain.port.answer_repository import AnswerRepository
from app.contexts.consultation.domain.port.conversation_repository import ConversationRepository
from app.contexts.consultation.domain.port.generator import GenerationUnavailable
from app.contexts.consultation.domain.service.conversation_memory import (
    ConversationMemory,
    MemoryTurn,
)
from app.shared.errors import AppError, ConversationNotFoundError

logger = logging.getLogger(__name__)

INTERRUPTED_NOTE = "生成被中止，以上为已生成的部分，请核对后再使用。"
STREAM_FALLBACK_NOTE = "本次回答未经模型改写，直接依据所列资料整理。"


@dataclass(frozen=True)
class ChatEvent:
    """一条 SSE 事件。kind 对应事件名，data 交给接口层翻译成 JSON。"""

    kind: str
    data: dict


class ChatTurn:
    def __init__(
        self,
        *,
        pipeline: RagPipeline,
        conversations: ConversationRepository,
        answers: AnswerRepository,
        memory: ConversationMemory,
        generator=None,
    ) -> None:
        self._pipeline = pipeline
        self._conversations = conversations
        self._answers = answers
        self._memory = memory
        # 生成器单独持有：流式需要拿到它的 stream()，而管道只负责「准备」和「收尾」
        self._generator = generator

    # ------------------------------------------------------------------ 主流程
    def stream(self, conversation_id: str, text: str, operator: str = "") -> Iterator[ChatEvent]:
        try:
            conversation = self._load(conversation_id)
            # 历史只读一次：它既要用作指代消解的锚点，也要传给生成器
            history = self._memory.window(self._history(conversation_id))
            question = self._question(text, history, operator or conversation.operator)
        except AppError as exc:
            # 到这里响应还没开始，接口层可以按普通错误返回；
            # 但为了前端只有一条渲染路径，仍然用 error 事件表达
            yield ChatEvent("error", {"code": exc.code, "message": exc.user_message})
            return

        answer_id = uuid.uuid4().hex
        turn_index = conversation.turn_count + 1
        yield ChatEvent(
            "start",
            {
                "answer_id": answer_id,
                "conversation_id": conversation.conversation_id,
                "turn_index": turn_index,
                # 前端显示的是用户原话，不是补全后的检索串
                "question": (text or "").strip(),
            },
        )

        try:
            prep = self._pipeline.prepare(question)
        except Exception:
            logger.exception("会话 %s 的准备阶段失败", conversation_id)
            yield ChatEvent(
                "error",
                {"code": "internal_error", "message": "问答服务暂时不可用，请稍后再试。"},
            )
            return

        # 一条依据都没有：直接给「没找到 / 服务不可用」的那句话，不再走生成
        if prep.terminal is not None:
            outcome = prep.terminal
            answer = self._commit(conversation, answer_id, turn_index, text, outcome)
            yield ChatEvent("delta", {"text": outcome.content})
            yield ChatEvent("done", self._done_payload(answer, conversation))
            return

        fallback = self._pipeline.compose_fallback(prep)
        yield ChatEvent(
            "meta",
            {
                "answer_id": answer_id,
                "evidence": list(prep.context.evidence),
                "retrieval": prep.retrieval.trace.as_dict(),
                "reliability": fallback.reliability.value,
            },
        )

        buffer: list[str] = []
        used_model = False
        interrupted = False

        try:
            if self._can_stream(prep):
                scene = prep.interpretation.qa_type.value if prep.interpretation else OPEN_SCENE
                for chunk in self._generator.stream(
                    question, list(prep.context.evidence), scene, self._memory.as_pairs(history)
                ):
                    buffer.append(chunk)
                    yield ChatEvent("delta", {"text": chunk})
                used_model = True
            else:
                buffer.append(fallback.content)
                yield ChatEvent("delta", {"text": fallback.content})
        except GenerationUnavailable as exc:
            logger.info("模型不可用，本轮退回模板：%s（%s）", question.text, exc)
            if not buffer:
                buffer.append(fallback.content)
                yield ChatEvent("delta", {"text": fallback.content})
            else:
                # 已经吐出一部分了，那部分确实来自模型，不能当作模板回答
                used_model = True
        except GeneratorExit:
            # 用户点了停止 / 连接断了。先落库再退出——生成器退出后就不会再有机会写了
            self._commit_partial(conversation, answer_id, turn_index, text, prep, buffer, fallback)
            raise
        except Exception:
            logger.exception("流式生成中断，保留已输出内容：%s", question.text)
            interrupted = True
            if not buffer:
                buffer.append(fallback.content)
                yield ChatEvent("delta", {"text": fallback.content})
            else:
                used_model = True

        content = "".join(buffer).strip() or fallback.content
        outcome = self._pipeline.finish(
            prep,
            content=content,
            used_model=used_model,
            fallback=fallback,
        )
        if interrupted:
            outcome = replace(
                outcome,
                status=AnswerStatus.DEGRADED,
                notice=f"{outcome.notice} {INTERRUPTED_NOTE}".strip(),
            )

        answer = self._commit(conversation, answer_id, turn_index, text, outcome, interrupted=interrupted)
        yield ChatEvent("done", self._done_payload(answer, conversation))

    # ------------------------------------------------------------------ 内部
    def _question(self, text: str, history: list[MemoryTurn], operator: str) -> Question:
        """把用户原话变成「可检索、可理解」的问句。

        两段信息各司其职：
            text   补全后的问句——拿去实体识别、查图谱、检索
            asked  用户原话——拿去生成，避免模型把「主题句 + 追问」当成两个问题

        补全分两种情况。带「那 / 它 / 呢」等标记的追问，规则就能认出来；
        不带标记的（「孕妇能吃吗」「有什么副作用」）认不出来，只能反过来问管道：
        这句话自己点得出对象吗？点不出就说明还得靠上一轮的主题兜底。
        """
        rewritten = self._memory.standalone(text, history)
        if rewritten != text or not history:
            return Question(text=rewritten, asked=text, operator=operator)

        question = Question(text=rewritten, asked=text, operator=operator)
        understanding = self._pipeline.understand(question)
        if understanding is not None and understanding.subject_name:
            return question

        # 多理解一次是划算的：实体词典常驻内存，不查库；换来的是不把追问判成「没听懂」
        return Question(text=self._memory.anchored(text, history), asked=text, operator=operator)

    def _load(self, conversation_id: str) -> Conversation:
        conversation = self._conversations.get(conversation_id)
        if conversation is None:
            raise ConversationNotFoundError()
        return conversation

    def _history(self, conversation_id: str) -> list[MemoryTurn]:
        try:
            turns = self._answers.list_by_conversation(conversation_id)
        except Exception:
            # 历史取不到不该让这一轮答不了——最多是「它」指代不明
            logger.exception("读取会话历史失败，本轮按单轮处理：%s", conversation_id)
            return []
        return [
            MemoryTurn(question=turn.question, answer=turn.content)
            for turn in turns
            if (turn.content or "").strip()
        ]

    def _can_stream(self, prep) -> bool:
        return bool(
            self._generator is not None
            and callable(getattr(self._generator, "stream", None))
            and prep.context.evidence
            and prep.can_generate
        )

    def _commit_partial(
        self,
        conversation: Conversation,
        answer_id: str,
        turn_index: int,
        question_text: str,
        prep,
        buffer: list[str],
        fallback,
    ) -> None:
        content = "".join(buffer).strip()
        if not content:
            # 一个字都没吐出来，就没必要留一条空记录误导人
            logger.info("本轮在生成开始前被中止，不落库：%s", question_text)
            return
        try:
            outcome = self._pipeline.finish(
                prep, content=content, used_model=True, fallback=fallback
            )
        except Exception:
            logger.exception("中断收尾失败，按降级记录：%s", question_text)
            outcome = RagOutcome(
                content=content,
                status=AnswerStatus.DEGRADED,
                reliability=fallback.reliability,
                notice=INTERRUPTED_NOTE,
            )
        outcome = replace(
            outcome,
            status=AnswerStatus.DEGRADED,
            notice=f"{outcome.notice} {INTERRUPTED_NOTE}".strip(),
        )
        self._commit(conversation, answer_id, turn_index, question_text, outcome, interrupted=True)

    def _commit(
        self,
        conversation: Conversation,
        answer_id: str,
        turn_index: int,
        question_text: str,
        outcome: RagOutcome,
        *,
        interrupted: bool = False,
    ) -> Answer:
        answer = Answer(
            answer_id=answer_id,
            question=(question_text or "").strip(),
            content=outcome.content,
            status=outcome.status,
            reliability=outcome.reliability,
            notice=outcome.notice,
            evidence=outcome.evidence,
            operator=conversation.operator,
            created_at=datetime.now(),
            rag_trace=outcome.trace.as_dict(),
            grounding=outcome.grounding.as_dict() if outcome.grounding else {},
            used_model=outcome.used_model,
            conversation_id=conversation.conversation_id,
            turn_index=turn_index,
            interrupted=interrupted,
        )

        try:
            self._answers.save(answer)
        except Exception:
            logger.exception("会话 %s 第 %s 轮写入失败", conversation.conversation_id, turn_index)

        # 先把序号对齐到本轮，再 append——append 自己会 +1，
        # 这样即便前面有轮次落库失败，序号也不会重复
        conversation.turn_count = max(conversation.turn_count, turn_index - 1)
        conversation.append_turn(question_text)
        try:
            self._conversations.save(conversation)
        except Exception:
            logger.exception("会话 %s 状态更新失败", conversation.conversation_id)
        return answer

    @staticmethod
    def _done_payload(answer: Answer, conversation: Conversation) -> dict:
        return {"answer": answer, "conversation": conversation}
