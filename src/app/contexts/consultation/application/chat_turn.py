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

import hashlib
import logging
import threading
import time
import uuid
from collections import OrderedDict
from contextlib import contextmanager
from dataclasses import dataclass, replace
from datetime import datetime
from typing import Iterator

from app.contexts.consultation.application.rag_pipeline import (
    OPEN_SCENE,
    RagOutcome,
    RagPipeline,
)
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
from app.shared.errors import AppError, ConversationNotFoundError, InvalidQuestionError

logger = logging.getLogger(__name__)

INTERRUPTED_NOTE = "生成被中止，以上为已生成的部分，请核对后再使用。"
STREAM_FALLBACK_NOTE = "本次回答未经模型改写，直接依据所列资料整理。"

# 同一会话里「同一问题 + 同一历史」的并发请求，只让一个真正计算。
# 领跑者算完后把结果短 TTL 缓存，后到者直接复用，避免重复检索/重复调模型。
# 60 秒只覆盖「同时提交」这个窗口，不承担跨轮缓存——跨轮上下文不同，复用会串味。
TURN_REUSE_TTL_SECONDS = 60.0
TURN_REUSE_MAX_ENTRIES = 128


def _visible_total(known_total: int, shown: int, page_items: int) -> int:
    """对外的「依据总数」。

    图谱命中数是翻页池的大小；依据清单里还混着不参与翻页的条目（多步编排
    第二步的依据、文献摘录、召回补充）。总数按「用户最终能看到的条数」算，
    「另有 N 项」才对得上账。
    """
    return known_total + max(0, shown - page_items)


@dataclass(frozen=True)
class _RecentTurn:
    expires_at: float
    outcome: RagOutcome


class _KeyedLocks:
    """按 key 分段加锁，并引用计数清理，避免为每个问题永久留一把锁。"""

    def __init__(self) -> None:
        self._guard = threading.Lock()
        self._entries: dict[str, list] = {}  # key -> [Lock, refcount]

    @contextmanager
    def hold(self, key: str):
        with self._guard:
            entry = self._entries.get(key)
            if entry is None:
                entry = [threading.Lock(), 0]
                self._entries[key] = entry
            entry[1] += 1

        lock = entry[0]
        try:
            with lock:
                yield
        finally:
            with self._guard:
                entry[1] -= 1
                if entry[1] == 0:
                    self._entries.pop(key, None)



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
        # 同会话同问题并发去重 + 60 秒结果复用。只覆盖「同时提交」窗口。
        self._recent: OrderedDict[str, _RecentTurn] = OrderedDict()
        self._recent_lock = threading.Lock()
        self._turn_locks = _KeyedLocks()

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

        # 跨轮复用的键只对「自己点得出对象」的问句生成（详见 _is_self_contained）。
        question_key = (
            self._question_key(conversation_id, text)
            if self._is_self_contained(question)
            else ""
        )

        # 同一会话 + 同一问题 + 同一历史：并发请求共用一个计算结果。
        # 领跑者正常流式输出；后到者等它结束后直接复用，不重复检索/调模型。
        turn_key = self._turn_key(conversation_id, history, text)
        with self._turn_locks.hold(turn_key):
            # 等锁期间领跑者可能已经推进了会话，重新读一次拿正确的轮次号
            try:
                conversation = self._load(conversation_id)
            except AppError as exc:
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

            # 一级：同会话 + 同历史 + 同问题（并发去重窗口）
            reused = self._recall(turn_key)
            if reused is None:
                # 二级：同会话里重复问同一句话（忽略历史）。只复用「正常作答」，
                # 降级/依据不足的结论很快会变化，不能固化 60 秒。
                candidate = self._recall(question_key)
                if candidate is not None and candidate.status is AnswerStatus.ANSWERED:
                    reused = candidate
            if reused is not None:
                logger.info("复用同一会话的短期计算结果：%s", turn_key)
                reused = replace(reused, trace=replace(reused.trace, cached=True))
                if reused.evidence.items:
                    yield ChatEvent(
                        "meta",
                        {
                            "answer_id": answer_id,
                            "evidence": list(reused.evidence.items),
                            "evidence_total": _visible_total(
                                reused.evidence.known_total,
                                len(reused.evidence.items),
                                reused.trace.page_items,
                            ),
                            "evidence_truncated": _visible_total(
                                reused.evidence.known_total,
                                len(reused.evidence.items),
                                reused.trace.page_items,
                            )
                            > len(reused.evidence.items),
                            "retrieval": reused.trace.as_dict(),
                            "reliability": reused.reliability.value,
                        },
                    )
                yield ChatEvent("delta", {"text": reused.content})
                answer = self._commit(conversation, answer_id, turn_index, text, reused)
                yield ChatEvent("done", self._done_payload(answer, conversation))
                return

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
                self._remember(turn_key, outcome)
                if question_key:
                    self._remember(question_key, outcome)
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
                    "evidence_total": prep.evidence_total,
                    "evidence_truncated": prep.evidence_total > len(prep.context.evidence),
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

            self._remember(turn_key, outcome)
            if question_key:
                self._remember(question_key, outcome)
            answer = self._commit(conversation, answer_id, turn_index, text, outcome, interrupted=interrupted)
            yield ChatEvent("done", self._done_payload(answer, conversation))

    # ------------------------------------------------------------------ 并发复用
    @staticmethod
    def _turn_key(conversation_id: str, history: list[MemoryTurn], text: str) -> str:
        """同会话 + 同历史 + 同问题才算同一份计算。

        历史参与哈希是刻意的：同一句话在不同轮次上下文里含义不同，不能跨轮复用。
        """
        digest = hashlib.sha256()
        for turn in history:
            digest.update((turn.question or "").encode("utf-8"))
            digest.update(b"\x1f")
            digest.update((turn.answer or "").encode("utf-8"))
            digest.update(b"\x1e")
        normalized = " ".join((text or "").split())
        return f"{conversation_id}|{digest.hexdigest()[:16]}|{normalized}"

    @staticmethod
    def _question_key(conversation_id: str, text: str) -> str:
        """同会话 + 同一句话（不含历史）。

        用途和 _turn_key 不同：前者挡「同时问」，这里挡「隔了一轮再问一遍」。
        只对自包含问句生效——重复问「感冒吃什么药」可以直接复用上一轮结论；
        重复问「那孕妇能吃吗」不行，那句话的含义跟着上一轮主题走。
        """
        normalized = " ".join((text or "").split())
        return f"{conversation_id}|q|{normalized}"

    def _is_self_contained(self, question: Question) -> bool:
        """这句话自己能不能点出问答对象（不依赖上一轮主题）。"""
        try:
            understanding = self._pipeline.understand(question)
        except Exception:
            # 词典不可用时宁可不用跨轮缓存，也不要按字面张冠李戴
            return False
        return bool(understanding is not None and understanding.subject_name)

    # ------------------------------------------------------------------ 缓存运维
    def clear_cache(self) -> int:
        """清空多轮链路的短期复用缓存，返回清掉的条数（管理端 TC-050）。"""
        with self._recent_lock:
            cleared = len(self._recent)
            self._recent.clear()
        return cleared

    def cache_stats(self) -> dict:
        with self._recent_lock:
            size = len(self._recent)
        return {
            "enabled": True,
            "size": size,
            "ttl_seconds": TURN_REUSE_TTL_SECONDS,
        }

    def _recall(self, key: str) -> RagOutcome | None:
        if not key:
            return None
        now = time.monotonic()
        with self._recent_lock:
            entry = self._recent.get(key)
            if entry is None:
                return None
            if entry.expires_at <= now:
                self._recent.pop(key, None)
                return None
            self._recent.move_to_end(key)
            return entry.outcome

    def _remember(self, key: str, outcome: RagOutcome) -> None:
        with self._recent_lock:
            self._recent.pop(key, None)
            self._recent[key] = _RecentTurn(
                expires_at=time.monotonic() + TURN_REUSE_TTL_SECONDS,
                outcome=outcome,
            )
            while len(self._recent) > TURN_REUSE_MAX_ENTRIES:
                self._recent.popitem(last=False)

    # ------------------------------------------------------------------ 内部
    def _question(self, text: str, history: list[MemoryTurn], operator: str) -> Question:
        """把用户原话变成「可检索、可理解」的问句。

        两段信息各司其职：
            text   补全后的问句——拿去实体识别、查图谱、检索
            asked  用户原话——拿去生成，避免模型把「主题句 + 追问」当成两个问题

        补全分两种情况。带「那 / 它 / 呢」等标记的追问，规则就能认出来；
        不带标记的（「孕妇能吃吗」「有什么副作用」）认不出来，只能反过来问管道：
        这句话自己点得出对象吗？点不出就说明还得靠上一轮的主题兜底。

        补上去的「主题」不取上一轮原话，而是往回找**最近一句真正点了名**的问话
        （见 _topic_anchor）。原因是追问可以连着追问：实测四轮对话
        「感冒有哪些常见症状 → 该吃什么药 → 有什么不能吃」，第三轮补上的
        主题若是第二轮的「该吃什么药」，那句话里没有任何实体，补了等于没补，
        整句仍被判「没听懂」。往回找到第一轮的「感冒…」才接得上上文。
        """
        anchor = self._topic_anchor(history)
        rewritten = self._memory.standalone(text, history, anchor=anchor)
        if rewritten != text or not history:
            return Question(text=rewritten, asked=text, operator=operator)

        question = Question(text=rewritten, asked=text, operator=operator)
        understanding = self._pipeline.understand(question)
        if understanding is not None and understanding.subject_name:
            return question

        # 多理解一次是划算的：实体词典常驻内存，不查库；换来的是不把追问判成「没听懂」
        return Question(
            text=self._memory.anchored(text, history, anchor=anchor),
            asked=text,
            operator=operator,
        )

    def _topic_anchor(self, history: list[MemoryTurn]) -> str:
        """本轮追问该承接的主题句：最近一句自己点得出对象的问话。

        为什么不是「上一轮原话」？因为上一轮本身可能也是追问：
            「感冒有哪些症状」→「该吃什么药」→「有什么不能吃」
        第二轮的原话里没有实体，拿它当主题等于什么都没补，第三轮就会
        被判成「没听懂」——这正是用户看到的那次故障。

        为什么不是「最近一句不带追问标记的问话」？规则判断不出
        「该吃什么药」这种省略主语的句子。实体词典可以：它点不出对象，
        就继续往回找。判断只走内存，不查库。

        一句都没有时返回空串：宁可让管道按开放式问题处理，
        也不要把一句同样点不出对象的问话硬拼成「主题」。
        """
        for turn in reversed(history):
            question = (turn.question or "").strip()
            if question and self._points_at_subject(question):
                return question
        return ""

    def _points_at_subject(self, text: str) -> bool:
        """这句话自己点不点得出大健康对象。词典不可用时按「点不出」处理。"""
        try:
            understanding = self._pipeline.understand(Question(text=text))
        except InvalidQuestionError:
            # 老版本可能存下超长问话。它当不了主题句，跳过即可，不必报错
            return False
        except Exception:
            logger.exception("回看历史问话失败，按无主题处理：%s", text)
            return False
        return bool(understanding is not None and understanding.subject_name)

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
            # 没配密钥也要发请求，结果只会是「生成被中断」——先挡住，让它走模板
            and getattr(self._generator, "configured", True)
            and prep.context.evidence
            and prep.can_generate
            # 并列问句有一问没依据时，模板逐段作答比模型更完整（详见 RagPipeline._generate）
            and prep.sections_complete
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
