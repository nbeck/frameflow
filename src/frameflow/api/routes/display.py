"""Display client endpoints."""

from typing import Annotated, Any

from fastapi import APIRouter, Depends, HTTPException, Request
from fastapi import Path as FastAPIPath
from fastapi.responses import FileResponse

from frameflow.api.dependencies import (
    DISPLAY_ID_PATH_PATTERN,
    get_display_library_id,
    get_photo_service,
    require_display_token,
)
from frameflow.infrastructure.logging import get_logger
from frameflow.services import PhotoService

_logger = get_logger("frameflow.api.display")

router = APIRouter(
    prefix="/displays", tags=["displays"], dependencies=[Depends(require_display_token)]
)

_PHOTO_RESPONSES: dict[int | str, dict[str, Any]] = {
    200: {
        "content": {"image/jpeg": {}},
        "description": "Display JPEG, longest edge at most FRAMEFLOW_DISPLAY_MAX_EDGE pixels.",
    },
    401: {"description": "Missing or invalid display token."},
}


# photo.jpg: DAKboard's Photo URL block requires a URL ending in .jpg (ADR-0011).
@router.get("/{display_id}/photo.jpg", response_class=FileResponse, responses=_PHOTO_RESPONSES)
@router.get("/{display_id}/photo", response_class=FileResponse, responses=_PHOTO_RESPONSES)
def display_photo(
    display_id: Annotated[str, FastAPIPath(pattern=DISPLAY_ID_PATH_PATTERN)],
    request: Request,
    photo_service: Annotated[PhotoService, Depends(get_photo_service)],
    library_id: Annotated[str, Depends(get_display_library_id)],
) -> FileResponse:
    """Return the next photo in rotation for a display client, as a display JPEG."""

    try:
        served = photo_service.get_next_display_image(library_id, display_id)
    except Exception as exc:
        _logger.error("Rotation failed: display_id=%s", display_id, exc_info=True)
        raise HTTPException(status_code=500, detail="Photo rotation failed.") from exc

    if served is None:
        _logger.warning("No photos available: display_id=%s", display_id)
        raise HTTPException(
            status_code=503,
            detail="No photos available.",
            headers={"Retry-After": "300"},
        )

    client_ip = request.client.host if request.client else "unknown"
    _logger.info(
        "Photo served: display_id=%s photo_id=%s client_ip=%s",
        display_id,
        served.photo.id,
        client_ip,
    )

    # A reference photo has no original file name; its ID names the download instead.
    source_path = served.photo.source_path
    filename = f"{source_path.stem if source_path else served.photo.id}.jpg"

    return FileResponse(
        path=served.path,
        media_type="image/jpeg",
        filename=filename,
        content_disposition_type="inline",
        headers={
            "Cache-Control": "no-store, max-age=0",
            "X-Photo-Id": served.photo.id,
        },
    )
