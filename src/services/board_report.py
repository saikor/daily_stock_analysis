"""A self-contained browser view, shared by the web service and local exports."""

from pathlib import Path
from tempfile import NamedTemporaryFile

from jinja2 import Environment, FileSystemLoader, select_autoescape

from src.repositories import board_archive as repo
from src.services import board_insights

TEMPLATES = Environment(
    loader=FileSystemLoader(Path(__file__).resolve().parents[2] / "templates"),
    autoescape=select_autoescape(["html"]),
)


def render(data, versions, *, session, offline=False):
    template = TEMPLATES.get_template("board_review.html")
    data = {**data, "insights": board_insights.build(session, data)}
    by_date = {}
    for v in versions:
        if v["trade_date"] < data["trade_date"]:
            by_date.setdefault(v["trade_date"], []).append(v)
    recent = [repo.preferred(by_date[d]) for d in sorted(by_date)[-9:]] + [data]
    peak = max([v[k] or 0 for v in recent for k in ("closed", "broken")] + [1])
    return template.render(report=data, versions=versions, offline=offline, recent=recent, peak=peak)


def _publish(destination, text):
    with NamedTemporaryFile(mode="w", encoding="utf-8", dir=destination.parent, delete=False) as f:
        f.write(text)
    try:
        Path(f.name).replace(destination)
    finally:
        Path(f.name).unlink(missing_ok=True)


def export(database, directory: Path, *, rebuild=False, refresh_days=()):
    """Write new revision pages. An explicit re-export also refreshes old templates."""
    directory.mkdir(parents=True, exist_ok=True)
    with database.session_scope() as session:
        versions = repo.history(session, limit=None)
        if not versions:
            return None
        # Earlier sessions can be backfilled after this run. Include that context in the report only.
        latest = repo.preferred(versions)
        refresh = {str(d) for d in refresh_days}
        for v in versions:
            path = directory / f"{v['trade_date']}-{v['id']}.html"
            if rebuild or v["trade_date"] in refresh or v["id"] == latest["id"] or not path.exists():
                html = render(repo.detail(session, v["id"]), versions, session=session, offline=True)
                _publish(path, html)
                if v["id"] == latest["id"]:
                    index = html
    _publish(directory / "index.html", index)
    return directory / "index.html"
