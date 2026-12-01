"""统一异常处理。

两件事：
    1. 领域异常 → 带上人话提示的 JSON
    2. 未预期异常 → 500 + 通用提示，堆栈只进日志

这是需求 14.15「不应向用户直接暴露内部错误」的落点。
"""

from __future__ import annotations

import logging

from fastapi import FastAPI, Request
from fastapi.exceptions import RequestValidationError
from fastapi.responses import JSONResponse

from app.contexts.consultation.interfaces.http.schemas import ErrorResponse
from app.shared.errors import AppError

logger = logging.getLogger(__name__)


def register_error_handlers(app: FastAPI) -> None:
    @app.exception_handler(AppError)
    async def _handle_app_error(request: Request, exc: AppError) -> JSONResponse:
        # 技术细节只写日志，响应体只有 code + 人话
        logger.warning("业务异常 %s | %s %s | %s", exc.code, request.method, request.url.path, exc.detail or exc.user_message)
        return JSONResponse(
            status_code=exc.http_status,
            content=ErrorResponse(code=exc.code, message=exc.user_message).model_dump(),
        )

    @app.exception_handler(RequestValidationError)
    async def _handle_validation_error(request: Request, exc: RequestValidationError) -> JSONResponse:
        logger.info("请求参数校验失败 | %s %s | %s", request.method, request.url.path, exc.errors())
        return JSONResponse(
            status_code=422,
            content=ErrorResponse(code="invalid_request", message="请求参数格式不正确，请检查后重试。").model_dump(),
        )

    @app.exception_handler(Exception)
    async def _handle_unexpected(request: Request, exc: Exception) -> JSONResponse:
        logger.exception("未预期异常 | %s %s", request.method, request.url.path)
        return JSONResponse(
            status_code=500,
            content=ErrorResponse(code="internal_error", message="服务暂时不可用，请稍后再试。").model_dump(),
        )
