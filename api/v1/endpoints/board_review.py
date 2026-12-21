"""Read-only views of archived A-share closing observations."""

from datetime import date

from fastapi import APIRouter, Depends, Path, Query
from fastapi.responses import HTMLResponse
from sqlalchemy.orm import Session

from api.deps import get_db
from api.v1.errors import api_error
from api.v1.schemas.board_review import BoardReviewDetail, BoardReviewHistory, BoardReviewInsights
from api.v1.schemas.common import ErrorResponse
from src.repositories import board_archive
from src.services import board_insights, board_report


router = APIRouter(responses={401: {"model": ErrorResponse}, 422: {"model": ErrorResponse}})
_NOT_FOUND = {404: {"model": ErrorResponse}}
_MAX_RUN_ID = 2**63 - 1
_MAX_VERSIONS = 250


def _read(session: Session, run_id: int | None) -> dict:
    record = board_archive.detail(session, run_id) if run_id is not None else None
    if record is None:
        raise api_error(404, "board_review_run_not_found", "Board review archive not found")
    return record


@router.get("/runs", response_model=BoardReviewHistory)
def list_runs(
    day: date | None = None, limit: int = Query(100, ge=1, le=_MAX_VERSIONS), session: Session = Depends(get_db),
) -> dict:
    """List saved revisions, optionally restricted to one trading day."""
    return {"items": board_archive.history(session, day=day, limit=limit)}


@router.get("/runs/{run_id}", response_model=BoardReviewDetail, responses=_NOT_FOUND)
def get_run(run_id: int = Path(ge=1, le=_MAX_RUN_ID), session: Session = Depends(get_db)) -> dict:
    """Read a revision with its frozen members, stocks and evidence."""
    return _read(session, run_id)


@router.get("/runs/{run_id}/insights", response_model=BoardReviewInsights, responses=_NOT_FOUND)
def get_insights(run_id: int = Path(ge=1, le=_MAX_RUN_ID), session: Session = Depends(get_db)) -> dict:
    """Compare archived groups and unadjusted daily bars through the requested trading day."""
    return board_insights.build(session, _read(session, run_id))


@router.get("/replay", response_class=HTMLResponse, responses=_NOT_FOUND)
def get_replay(
    run_id: int = Query(ge=1, le=_MAX_RUN_ID), reveal: bool = False, session: Session = Depends(get_db),
) -> HTMLResponse:
    """Review a fixed revision. Only an explicit reveal reads the following session."""
    return HTMLResponse(
        board_report.render_replay(session, _read(session, run_id), reveal=reveal),
        headers={"Cache-Control": "no-store", "Referrer-Policy": "no-referrer"},
    )


@router.get("/report", response_class=HTMLResponse, responses=_NOT_FOUND)
def get_report(
    run_id: int | None = Query(None, ge=1, le=_MAX_RUN_ID), session: Session = Depends(get_db),
) -> HTMLResponse:
    """Render the preferred revision of the latest trading day or an explicit archive ID."""
    versions = board_archive.history(session, limit=_MAX_VERSIONS)
    if run_id is None:
        best = board_archive.preferred(versions)
        run_id = best["id"] if best else None
    return HTMLResponse(
        board_report.render(_read(session, run_id), versions, offline=False, session=session),
        headers={"Cache-Control": "no-store", "Referrer-Policy": "no-referrer"},
    )
