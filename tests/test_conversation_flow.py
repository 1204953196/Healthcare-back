"""多轮助手链路测试：会话聚合规则、记忆窗口、流式编排。

重点钉住两件事：
    1. 追问补全（「那孕妇能吃吗」要能用上一轮的主题去检索）
    2. 流式事件顺序，以及中途断掉时「已输出的内容仍然落库」
"""

from __future__ import annotations

import pytest

from app.contexts.consultation.application.chat_turn import ChatTurn
from app.contexts.consultation.application.conversations import GetConversation, ListConversations
from app.contexts.consultation.application.start_conversation import StartConversation
from app.contexts.consultation.application.rag_pipeline import RagPipeline
from app.contexts.consultation.domain.model.answer import AnswerStatus
from app.contexts.consultation.domain.model.conversation import UNTITLED, Conversation
from app.contexts.consultation.domain.model.entity_dictionary import EntityDictionary
from app.contexts.consultation.domain.model.evidence import Evidence, EvidenceBundle, EvidenceKind
from app.contexts.consultation.domain.model.qa_type import HealthObject, QaType
from app.contexts.consultation.domain.model.retrieval import (
    RetrievalQuery,
    RetrievalResult,
    RetrievalTrace,
    RetrievedChunk,
)
from app.contexts.consultation.domain.service.answer_composer import AnswerComposer
from app.contexts.consultation.domain.service.conversation_memory import (
    ConversationMemory,
    MemoryTurn,
)
from app.contexts.consultation.domain.service.question_classifier import QuestionClassifier
from app.contexts.consultation.infrastructure.memory_answer_repository import InMemoryAnswerRepository
from app.contexts.consultation.infrastructure.memory_conversation_repository import (
    InMemoryConversationRepository,
)

# --------------------------------------------------------------------------- #
# 假实现
# --------------------------------------------------------------------------- #
class FakeDictionaryPort:
    def __init__(self, names: tuple[str, ...] = ("感冒",)) -> None:
        self._names = names

    def load(self) -> EntityDictionary:
        return EntityDictionary(names_by_object={HealthObject.DISEASE: self._names})


class FakeKnowledge:
    name = "假图谱"

    def __init__(self) -> None:
        self.qa_types: list = []
        self.subjects: list[str] = []

    def query(self, interpretation) -> EvidenceBundle:
        self.qa_types.append(interpretation.qa_type)
        self.subjects.append(interpretation.subject_name)
        return EvidenceBundle(items=[Evidence(kind=EvidenceKind.GRAPH, title="咳嗽")])


class FakeRetriever:
    name = "假检索"
    index_version = "idx-test"

    def retrieve(self, query: RetrievalQuery) -> RetrievalResult:
        chunk = RetrievedChunk(
            chunk_id="cold:0002",
            doc_id="cold",
            doc_title="普通感冒诊治共识",
            page=3,
            text="普通感冒多为自限性，注意休息、多饮水。",
            score=0.86,
        )
        return RetrievalResult(
            chunks=(chunk,),
            trace=RetrievalTrace(executed=True, candidates=1, kept=1, top_score=0.86),
        )


class FakeStreamGenerator:
    name = "假模型"

    def __init__(self, chunks: tuple[str, ...] = ("普通感冒多为自限性[1]，", "注意休息。"), fail_at=None):
        self._chunks = chunks
        self._fail_at = fail_at
        self.questions: list[str] = []
        self.prompts: list = []  # 完整 Question，便于验证 prompt_text
        self.histories: list[tuple] = []

    def generate(self, question, evidences, scene: str) -> str:
        return "".join(self._chunks)

    def stream(self, question, evidences, scene: str, history=()):
        self.questions.append(question.text)
        self.prompts.append(question)
        self.histories.append(tuple(history))
        for index, chunk in enumerate(self._chunks):
            if self._fail_at is not None and index == self._fail_at:
                raise RuntimeError("模型连接断了")
            yield chunk


def _pipeline(generator=None, knowledge=None, names: tuple[str, ...] = ("感冒",)) -> RagPipeline:
    return RagPipeline(
        classifier=QuestionClassifier(FakeDictionaryPort(names)),
        knowledge=knowledge or FakeKnowledge(),
        composer=AnswerComposer(),
        retriever=FakeRetriever(),
        generator=generator,
        top_k=2,
    )


def _chat(generator=None, knowledge=None, names: tuple[str, ...] = ("感冒",)):
    conversations = InMemoryConversationRepository()
    answers = InMemoryAnswerRepository()
    pipeline = _pipeline(generator, knowledge, names)
    chat = ChatTurn(
        pipeline=pipeline,
        conversations=conversations,
        answers=answers,
        memory=ConversationMemory(max_turns=4, char_budget=800),
        generator=generator,
    )
    return chat, conversations, answers


# --------------------------------------------------------------------------- #
# 会话聚合
# --------------------------------------------------------------------------- #
def test_first_question_becomes_title():
    conversation = Conversation.start("c1")
    assert conversation.title == UNTITLED

    conversation.append_turn("感冒了平时该注意点什么？")
    assert conversation.title == "感冒了平时该注意点什么"
    assert conversation.turn_count == 1


def test_manual_title_is_not_overwritten():
    conversation = Conversation.start("c1", title="老客户咨询")
    conversation.append_turn("感冒有什么症状")
    assert conversation.title == "老客户咨询"


# --------------------------------------------------------------------------- #
# 记忆
# --------------------------------------------------------------------------- #
def test_follow_up_needs_context_and_gets_anchor():
    memory = ConversationMemory()
    turns = [MemoryTurn("感冒有什么症状", "咳嗽、鼻塞")]

    assert memory.needs_context("那孕妇能吃吗") is True
    rewritten = memory.standalone("那孕妇能吃吗", turns)
    assert "感冒有什么症状" in rewritten
    assert "那孕妇能吃吗" in rewritten


def test_self_contained_question_is_not_rewritten():
    memory = ConversationMemory()
    turns = [MemoryTurn("感冒有什么症状", "咳嗽")]

    assert memory.needs_context("高血压怎么预防") is False
    assert memory.standalone("高血压怎么预防", turns) == "高血压怎么预防"


def test_false_friend_is_not_treated_as_pronoun():
    """「其它注意事项」不是追问，不该被补上上一轮问题。"""
    memory = ConversationMemory()
    assert memory.needs_context("其它注意事项有哪些") is False


def test_window_drops_oldest_when_budget_exceeded():
    memory = ConversationMemory(max_turns=6, char_budget=200)
    turns = [MemoryTurn("问" * 80, "答" * 80) for _ in range(5)]

    kept = memory.window(turns)
    assert 1 <= len(kept) < len(turns)


# --------------------------------------------------------------------------- #
# 流式编排
# --------------------------------------------------------------------------- #
def test_stream_emits_start_meta_delta_done():
    generator = FakeStreamGenerator()
    chat, conversations, answers = _chat(generator)
    conversation = StartConversation(conversations).execute(operator="张医生")

    events = list(chat.stream(conversation.conversation_id, "感冒有什么症状"))

    assert [e.kind for e in events] == ["start", "meta", "delta", "delta", "done"]
    assert events[0].data["turn_index"] == 1

    done = events[-1].data
    answer = done["answer"]
    assert answer.conversation_id == conversation.conversation_id
    assert answer.turn_index == 1
    assert answer.used_model is True
    assert "注意休息" in answer.content

    saved = answers.list_by_conversation(conversation.conversation_id)
    assert len(saved) == 1
    assert conversations.get(conversation.conversation_id).turn_count == 1


def test_second_turn_brings_history_and_rewrites_follow_up():
    generator = FakeStreamGenerator()
    chat, conversations, _ = _chat(generator)
    conversation = StartConversation(conversations).execute()

    list(chat.stream(conversation.conversation_id, "感冒有什么症状"))
    list(chat.stream(conversation.conversation_id, "那孕妇能吃吗"))

    # 第二轮交给管道的问句应该已经被补成能独立成立的问题
    assert "感冒有什么症状" in generator.questions[-1]
    # 历史也一并交给生成器，模型才知道「那」指什么
    assert generator.histories[-1]


def test_follow_up_keeps_topic_and_follows_its_own_intent():
    """上下文问答要成立：第二轮的实体来自上一轮，意图来自这一轮本身。

    回归的是「那孕妇能吃吗」被答成「疾病描述」——上一轮的意图劫持了这一轮，
    拿到的依据跟问题无关，模型只能说「资料不足」，看起来就像上下文没生效。
    """
    generator = FakeStreamGenerator()
    knowledge = FakeKnowledge()
    chat, conversations, _ = _chat(generator, knowledge)
    conversation = StartConversation(conversations).execute()

    # 词典里只有「感冒」，第二轮的「孕妇」要靠上一轮的主题才落得到实体上
    list(chat.stream(conversation.conversation_id, "感冒有什么症状"))
    list(chat.stream(conversation.conversation_id, "那孕妇能吃吗"))

    assert knowledge.qa_types[-1] is QaType.DISEASE_NO_EAT


def test_follow_up_without_pronoun_still_borrows_previous_topic():
    """「孕妇能吃吗」不带「那/它」，规则认不出来，但句子里也没有对象。

    这类追问靠「这句话自己点不出对象」来触发补全，否则会被判成「没听懂」——
    用户看到的就是「上下文没生效」。
    """
    knowledge = FakeKnowledge()
    chat, conversations, _ = _chat(FakeStreamGenerator(), knowledge)
    conversation = StartConversation(conversations).execute()

    list(chat.stream(conversation.conversation_id, "感冒有什么症状"))
    list(chat.stream(conversation.conversation_id, "孕妇能吃吗"))

    assert knowledge.subjects[-1] == "感冒"
    assert knowledge.qa_types[-1] is QaType.DISEASE_NO_EAT


def test_new_topic_in_follow_up_wins_over_previous_topic():
    """追问里自己点了名的新对象要优先，不能被上一轮的主题句压住。"""
    knowledge = FakeKnowledge()
    chat, conversations, _ = _chat(
        FakeStreamGenerator(), knowledge, names=("感冒", "高血压")
    )
    conversation = StartConversation(conversations).execute()

    list(chat.stream(conversation.conversation_id, "感冒有什么症状"))
    list(chat.stream(conversation.conversation_id, "高血压怎么预防"))

    assert knowledge.subjects[-1] == "高血压"


def test_generator_sees_the_original_question_not_the_rewritten_one():
    """拼出来的检索问句不能原样交给模型：它会当成两个问题分别作答。"""
    generator = FakeStreamGenerator()
    chat, conversations, _ = _chat(generator)
    conversation = StartConversation(conversations).execute()

    list(chat.stream(conversation.conversation_id, "感冒有什么症状"))
    list(chat.stream(conversation.conversation_id, "那孕妇能吃吗"))

    question = generator.prompts[-1]
    assert question.text != "那孕妇能吃吗"
    assert question.prompt_text == "那孕妇能吃吗"


def test_closing_the_stream_midway_persists_partial_answer():
    """客户端点「停止」时生成器会被 close()，半截回答必须落库。

    不落库的后果不只是丢一段话：这一轮的问答不在历史里，下一轮追问就
    完全没有上下文可继承。
    """
    generator = FakeStreamGenerator(chunks=("第一段。", "第二段。", "第三段。"))
    chat, conversations, answers = _chat(generator)
    conversation = StartConversation(conversations).execute()

    events = chat.stream(conversation.conversation_id, "感冒怎么办")
    assert next(events).kind == "start"
    next(events)  # meta
    assert next(events).data["text"] == "第一段。"
    events.close()  # 等同于连接断开时路由层做的事

    saved = answers.list_by_conversation(conversation.conversation_id)
    assert len(saved) == 1
    assert saved[0].interrupted is True
    assert saved[0].content.startswith("第一段。")
    assert conversations.get(conversation.conversation_id).turn_count == 1


def test_interrupted_stream_keeps_partial_content():
    generator = FakeStreamGenerator(chunks=("第一段。", "第二段。"), fail_at=1)
    chat, conversations, answers = _chat(generator)
    conversation = StartConversation(conversations).execute()

    events = list(chat.stream(conversation.conversation_id, "感冒怎么办"))

    kinds = [e.kind for e in events]
    assert kinds[0] == "start" and kinds[-1] == "done"

    saved = answers.list_by_conversation(conversation.conversation_id)
    assert len(saved) == 1
    assert saved[0].interrupted is True
    assert saved[0].status is AnswerStatus.DEGRADED
    # 只保留已输出的部分；结尾会由收尾阶段补上合规边界提示
    assert saved[0].content.startswith("第一段。")
    assert "第二段" not in saved[0].content


def test_unknown_conversation_reports_not_found():
    chat, _, _ = _chat(FakeStreamGenerator())
    events = list(chat.stream("not-exist", "感冒怎么办"))
    assert events[0].kind == "error"
    assert events[0].data["code"] == "conversation_not_found"


def test_detail_returns_turns_in_order():
    chat, conversations, answers = _chat(FakeStreamGenerator())
    conversation = StartConversation(conversations).execute()
    list(chat.stream(conversation.conversation_id, "第一个问题"))
    list(chat.stream(conversation.conversation_id, "第二个问题"))

    detail = GetConversation(conversations, answers).execute(conversation.conversation_id)
    assert [turn.turn_index for turn in detail.turns] == [1, 2]


def test_empty_conversation_is_hidden_from_list():
    """点了新建却没提问的空壳不进列表，否则历史页会被「新咨询」淹掉。"""
    conversations = InMemoryConversationRepository()
    conversations.save(Conversation.start("draft"))

    talked = Conversation.start("talked")
    talked.append_turn("感冒有什么症状")
    conversations.save(talked)

    items = ListConversations(conversations).execute()
    assert [item.conversation_id for item in items] == ["talked"]
