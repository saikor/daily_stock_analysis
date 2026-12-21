"""Private, same-origin practice book. Only an explicit watch refresh may request quotes."""

from typing import Annotated

from fastapi import APIRouter, Depends, Path, Request, Response
from fastapi.responses import HTMLResponse
from sqlalchemy.orm import Session

from api.deps import get_db
from api.v1.errors import api_error
from api.v1.schemas.board_practice import PracticeDecision, PracticeReview
from src.services import board_practice as service
from src.services import board_watch
from src.services.board_report import TEMPLATES


def _private(request: Request, response: Response):
    response.headers["Cache-Control"] = "private, no-store"
    response.headers["Referrer-Policy"] = "no-referrer"
    response.headers["X-Frame-Options"] = "DENY"
    origin = request.headers.get("origin")
    if origin and origin != f"{request.url.scheme}://{request.url.netloc}":
        raise api_error(403, "foreign_origin", "请从练习本所在的站点打开页面。")
    if request.method == "POST" and request.headers.get("X-Board-Practice") != "1":
        raise api_error(403, "missing_practice_header", "请在练习本页面提交。")


router = APIRouter(dependencies=[Depends(_private)])
Key = Annotated[int, Path(ge=1, le=2**63 - 1)]
Database = Annotated[Session, Depends(get_db)]


def _call(session, function, *args, write=False, **kwargs):
    try:
        result = function(session, *args, **kwargs)
        if write:
            session.commit()
        return result
    except service.PracticeError as exc:
        session.rollback()
        raise api_error(exc.status, exc.key, exc.message) from exc


@router.get("/book", response_class=HTMLResponse)
def notebook(response: Response) -> str:
    """The shell contains no past attempts or future observations."""
    response.headers["Content-Security-Policy"] = (
        "default-src 'none'; script-src 'unsafe-inline'; style-src 'unsafe-inline'; "
        "connect-src 'self'; base-uri 'none'; form-action 'self'; frame-ancestors 'none'"
    )
    return TEMPLATES.get_template("board_practice.html").render()


@router.get("/days")
def available_days(session: Database) -> dict:
    return {"items": service.days(session)}


@router.get("/watch")
def watch(session: Database) -> dict:
    return board_watch.observe(session)


@router.post("/watch")
def refresh_watch(session: Database) -> dict:
    return board_watch.observe(session, refresh=True)


@router.get("/sheets/{run_id}")
def practice_sheet(run_id: Key, session: Database) -> dict:
    return _call(session, service.sheet, run_id)


@router.post("/attempts")
def submit(decision: PracticeDecision, session: Database) -> dict:
    return _call(session, service.save, decision.model_dump(), write=True)


@router.get("/attempts")
def attempts(session: Database) -> dict:
    return service.history(session)


@router.get("/mistakes")
def mistakes(session: Database) -> dict:
    return service.mistakes(session)


@router.get("/attempts/{attempt_id}/retry")
def retry_question(attempt_id: Key, session: Database) -> dict:
    return _call(session, service.retry_question, attempt_id)


@router.post("/attempts/{attempt_id}/retry")
def retry(attempt_id: Key, decision: PracticeDecision, session: Database) -> dict:
    return _call(session, service.retry, attempt_id, decision.model_dump(), write=True)


@router.get("/attempts/{attempt_id}")
def attempt(attempt_id: Key, session: Database) -> dict:
    return _call(session, service.detail, attempt_id)


@router.post("/attempts/{attempt_id}/reveal")
def reveal(attempt_id: Key, session: Database, accept_unknown: bool = False) -> dict:
    return _call(session, service.reveal, attempt_id, write=True, accept_unknown=accept_unknown)


@router.post("/attempts/{attempt_id}/review")
def review(attempt_id: Key, review: PracticeReview, session: Database) -> dict:
    return _call(session, service.review, attempt_id, review.tag, review.note, write=True)


@router.get("/export")
def export(response: Response, session: Database) -> dict:
    """Export public market facts and grading fields without personal free text."""
    response.headers["Content-Disposition"] = 'attachment; filename="board-practice.json"'
    return service.history(session, anonymous=True)
