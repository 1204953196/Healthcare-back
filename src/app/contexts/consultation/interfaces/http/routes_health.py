"""路由：健康检查（FR-030）。"""

from __future__ import annotations

from fastapi import APIRouter, Request

from app.contexts.consultation.interfaces.http.schemas import HealthResponse

router = APIRouter(tags=["系统"])


@router.get(
    "/health",
    response_model=HealthResponse,
    summary="服务健康检查",
    description="检查问答服务及其依赖是否可用。status=down 时问答主链路无法工作。",
)
def health(request: Request) -> HealthResponse:
    container = request.app.state.container
    report = container.check_health.execute()
    return HealthResponse(**report.to_dict())
