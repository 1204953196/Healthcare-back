"""应用入口。

启动（在 Healthcare-back 目录下执行）：
    python -m uvicorn app.main:app --reload --app-dir src --host 127.0.0.1 --port 8000
--app-dir 指向 src，reload 派生的子进程才能 import app；不写它就必须先设
PYTHONPATH（要用绝对路径，相对路径"src"的含义取决于当前目录）。
"""

from __future__ import annotations

import logging
from contextlib import asynccontextmanager

from fastapi import FastAPI, Request

from app.bootstrap import build_container
from app.config import Settings, get_settings
from app.contexts.consultation.interfaces.http.error_handlers import register_error_handlers
from app.contexts.consultation.interfaces.http.routes_conversations import (
    router as conversations_router,
)
from app.contexts.consultation.interfaces.http.routes_health import router as health_router
from app.contexts.consultation.interfaces.http.routes_qa import router as qa_router
from app.contexts.management.interfaces.http.routes_answers import router as admin_answers_router
from app.contexts.management.interfaces.http.routes_auth import router as admin_auth_router
from app.contexts.management.interfaces.http.routes_config import router as admin_config_router
from app.contexts.management.interfaces.http.routes_documents import router as admin_documents_router
from app.contexts.management.interfaces.http.routes_graph import router as admin_graph_router
from app.contexts.management.interfaces.http.routes_nodes import router as admin_nodes_router
from app.contexts.management.interfaces.http.routes_ontology import router as admin_ontology_router
from app.contexts.management.interfaces.http.routes_operations import router as admin_operations_router
from app.contexts.management.interfaces.http.routes_relations import router as admin_relations_router
from app.contexts.management.interfaces.http.routes_users import router as admin_users_router
from app.shared.logging import setup_logging

logger = logging.getLogger(__name__)

DESCRIPTION = """素.问 AI 问答系统后端。

面向大健康企业内部咨询人员：以多轮对话的方式提问，逐字获取带依据参考的回答，
回答直接呈现给用户。系统定位为信息咨询工具，不构成诊断或处方。
"""


def create_app(settings: Settings | None = None) -> FastAPI:
    """组装应用。

    接收 settings 参数是为了让测试可以塞一份自定义配置进来，
    不必去读真实的 .env。
    """
    settings = settings or get_settings()
    setup_logging(settings.log_level)
    container = build_container(settings)

    @asynccontextmanager
    async def lifespan(_: FastAPI):
        logger.info(
            "%s v%s 已启动 | 环境=%s | 持久化=%s 缓存=%s 文献=%s",
            settings.app.name,
            settings.app.version,
            settings.env,
            settings.features.persistence,
            settings.features.cache,
            settings.features.rag,
        )
        # 后台预热向量模型等重依赖：不做的话，进程起来后的第一个问题要等 10 秒以上
        if container.start_warmup():
            logger.info("已启动后台预热（向量模型 / 实体词典 / 检索索引）")
        yield
        container.close()
        logger.info("外部连接已释放，服务退出")

    app = FastAPI(
        title=settings.app.name,
        version=settings.app.version,
        description=DESCRIPTION,
        lifespan=lifespan,
        docs_url="/docs",
        openapi_url="/openapi.json",
    )

    # 容器挂在 app.state 上，路由通过 request.app.state.container 取用
    app.state.container = container

    @app.middleware("http")
    async def admin_no_store(request: Request, call_next):
        """管理端响应一律不缓存。

        列表/详情是「谁登录谁看到」的实时状态。中间层或浏览器缓存了上一次的
        GET，删除、发布、审核之后拿到的就还是旧数据——表象是「删了还在」。
        no-store 让每次管理操作后的刷新都真正落到服务端。
        """
        response = await call_next(request)
        if request.url.path.startswith(f"{settings.app.api_prefix}/admin"):
            response.headers["Cache-Control"] = "no-store"
        return response

    register_error_handlers(app)
    app.include_router(health_router)
    # 多轮助手：会话管理与 SSE 流式问答（前端主入口）
    app.include_router(conversations_router, prefix=settings.app.api_prefix)
    # 兼容保留：改造前的单轮问答，老客户端还能用
    app.include_router(qa_router, prefix=settings.app.api_prefix)
    # 管理后台：与咨询侧同一进程，但所有路由都要过 X-Admin-Token
    admin_prefix = f"{settings.app.api_prefix}/admin"
    for router in (
        admin_auth_router,
        admin_answers_router,
        admin_graph_router,
        admin_nodes_router,
        admin_relations_router,
        admin_ontology_router,
        admin_documents_router,
        admin_config_router,
        admin_operations_router,
        admin_users_router,
    ):
        app.include_router(router, prefix=admin_prefix)

    return app


app = create_app()
