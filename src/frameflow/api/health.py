from typing import Annotated

from fastapi import APIRouter, Depends, Response, status

from frameflow.api.dependencies import get_health_probe
from frameflow.api.schemas import HealthResponse
from frameflow.services.health_probe import HealthProbe

router = APIRouter(tags=["health"])


@router.get(
    "/health",
    response_model=HealthResponse,
    responses={503: {"model": HealthResponse, "description": "The database cannot save changes."}},
)
def health(
    response: Response, probe: Annotated[HealthProbe, Depends(get_health_probe)]
) -> HealthResponse:
    """Health endpoint for Docker and monitoring: 503 if the database cannot take a write.

    Open to anyone, so the body never says why; the log does.
    """

    if probe.writable():
        return HealthResponse(status="ok")
    response.status_code = status.HTTP_503_SERVICE_UNAVAILABLE
    return HealthResponse(status="unavailable")
