"""依赖装配。

说白了就是一个手写的小容器：读配置 → 造客户端 → 造用例 → 塞进 app.state。
不用 DI 框架，因为对象图还很浅，手写反而一眼看得清谁依赖谁。

开关在这里起作用：
    persistence=false → 用内存仓储（重启即丢，但问答照跑）
    cache=false       → 不构造缓存对象，用例里填空即可
"""

from __future__ import annotations

from dataclasses import dataclass

from app.config import Settings
from app.contexts.consultation.application.ask_question import AskQuestion
from app.contexts.consultation.application.check_health import CheckHealth
from app.contexts.consultation.application.get_answer import GetAnswer
from app.contexts.consultation.application.list_answers import ListAnswers
from app.contexts.consultation.application.review_answer import ReviewAnswer
from app.contexts.consultation.domain.port.answer_repository import AnswerRepository
from app.contexts.consultation.domain.port.cache import AnswerCache
from app.contexts.consultation.domain.port.generator import AnswerGeneratorPort
from app.contexts.consultation.domain.port.literature import LiteraturePort
from app.contexts.consultation.domain.service.answer_composer import AnswerComposer
from app.contexts.consultation.domain.service.question_classifier import QuestionClassifier
from app.contexts.consultation.domain.service.question_complexity import ComplexityJudge
from app.contexts.consultation.infrastructure.answer_cache_redis import RedisAnswerCache
from app.contexts.consultation.infrastructure.answer_repository_mysql import MySQLAnswerRepository
from app.contexts.consultation.infrastructure.deepseek_generator import DeepSeekGenerator
from app.contexts.consultation.infrastructure.embedding import EmbeddingModel
from app.contexts.consultation.infrastructure.memory_answer_repository import InMemoryAnswerRepository
from app.contexts.consultation.infrastructure.milvus_literature import MilvusLiterature
from app.contexts.consultation.infrastructure.mysql_client import MySQLClient
from app.contexts.consultation.infrastructure.neo4j_client import Neo4jClient
from app.contexts.consultation.infrastructure.neo4j_dictionary import Neo4jEntityDictionary
from app.contexts.consultation.infrastructure.neo4j_knowledge import Neo4jKnowledge
from app.contexts.consultation.infrastructure.probes import MySQLProbe, Neo4jProbe, RedisProbe
from app.contexts.consultation.infrastructure.redis_client import RedisClient


@dataclass
class Container:
    """本次进程内共享的实例集合。"""

    settings: Settings
    neo4j: Neo4jClient
    mysql: MySQLClient
    redis: RedisClient
    check_health: CheckHealth
    ask_question: AskQuestion
    list_answers: ListAnswers
    get_answer: GetAnswer
    review_answer: ReviewAnswer

    def close(self) -> None:
        self.neo4j.close()
        self.mysql.close()
        self.redis.close()


def build_container(settings: Settings) -> Container:
    neo4j = Neo4jClient(settings.neo4j)
    mysql = MySQLClient(settings.mysql)
    redis = RedisClient(settings.redis)

    # ---- 领域能力 ----
    knowledge = Neo4jKnowledge(neo4j, settings.neo4j)
    dictionary = Neo4jEntityDictionary(neo4j)
    classifier = QuestionClassifier(dictionary)
    composer = AnswerComposer()
    complexity = ComplexityJudge()

    # ---- 可替换的实现：跟随开关 ----
    repository: AnswerRepository = (
        MySQLAnswerRepository(mysql) if settings.features.persistence else InMemoryAnswerRepository()
    )
    cache: AnswerCache | None = RedisAnswerCache(redis, settings.redis) if settings.features.cache else None

    # 文献检索要加载 2G 的向量模型，只在开启时才构造（模型本身仍是懒加载）
    literature: LiteraturePort | None = None
    if settings.features.rag:
        literature = MilvusLiterature(settings.rag, EmbeddingModel(settings.rag.embedding_model))

    # 没配密钥就不接生成——此时回答由模板组织，功能不受影响
    generator: AnswerGeneratorPort | None = None
    if settings.llm.configured:
        generator = DeepSeekGenerator(settings.llm)

    ask_question = AskQuestion(
        classifier=classifier,
        knowledge=knowledge,
        composer=composer,
        repository=repository,
        cache=cache,
        literature=literature,
        generator=generator,
        complexity=complexity,
        mixed_literature_limit=settings.rag.mixed_limit,
        mixed_min_score=settings.rag.mixed_min_score,
    )

    # 只探「真的会用到」的依赖。没开启持久化就去探 MySQL，只会制造假告警。
    probes = [Neo4jProbe(neo4j)]
    if settings.features.persistence:
        probes.append(MySQLProbe(mysql))
    if settings.features.cache:
        probes.append(RedisProbe(redis))
    if literature is not None:
        probes.append(literature)  # 它自带 check()，本身就是个探针

    check_health = CheckHealth(
        probes,
        service=settings.app.name,
        version=settings.app.version,
        env=settings.env,
        required={"知识图谱(Neo4j)"},  # 没有图谱就答不了，它是唯一硬依赖
    )

    return Container(
        settings=settings,
        neo4j=neo4j,
        mysql=mysql,
        redis=redis,
        check_health=check_health,
        ask_question=ask_question,
        list_answers=ListAnswers(repository),
        get_answer=GetAnswer(repository),
        review_answer=ReviewAnswer(repository),
    )
