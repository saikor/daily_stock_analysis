"""Same-session differences of archived observations. No market or network lookups."""

from collections import Counter, defaultdict
from datetime import date, datetime

from src.repositories import board_archive as repo


def _identity(item):
    # The attribution URL points to a paginated list. Documents need a stable article URL.
    return (item["kind"], item["code"], item["source"], "" if item["kind"] == "attribution" else item["url"])


def _by_article(items):
    grouped = defaultdict(dict)
    for item in items:
        content = (item["title"], item.get("summary"), tuple(item.get("themes") or ()))
        grouped[_identity(item)][content] = item
    return grouped


def _evidence(before, after):
    old, new = _by_article(before), _by_article(after)
    for key in sorted(old.keys() | new.keys()):
        left, right = old[key], new[key]
        removed = [v for k, v in left.items() if k not in right]
        added = [v for k, v in right.items() if k not in left]
        if len(removed) == len(added) == 1:
            yield {"status": "revised", "before": removed[0], "after": added[0]}
        else:
            # Ambiguous matches must not manufacture a revision.
            for item in added:
                yield {"status": "new", "before": None, "after": item}
            for item in removed:
                yield {"status": "not_seen", "before": item, "after": None}


def _membership(theme):
    if not theme:
        return None
    size = len(theme["members"])
    return {"name": theme["name"], "count": size, "expected": theme.get("expected"),
            "complete": theme["complete"] and theme.get("expected") == size}


def _themes(previous, current):
    def index(run):
        source = run["sources"].get("themes", {}).get("source")
        return {(source, t["id"]): t for t in run["themes"]}

    old, new = index(previous), index(current)
    for key in sorted(old.keys() | new.keys(), key=lambda k: (k[0] or "", k[1])):
        left, right = _membership(old.get(key)), _membership(new.get(key))
        added, missing = [], []
        if not left or not right:
            status = "new" if right else "not_seen"
        elif not left["complete"] or not right["complete"] or previous["is_backfill"] or current["is_backfill"]:
            if left == right and old[key]["members"] == new[key]["members"]:
                continue
            status = "coverage"
        else:
            a = {m["code"]: m for m in old[key]["members"]}
            b = {m["code"]: m for m in new[key]["members"]}
            added = [b[c] for c in sorted(b.keys() - a.keys())]
            missing = [a[c] for c in sorted(a.keys() - b.keys())]
            if not added and not missing and left["name"] == right["name"]:
                continue
            status = "revised"
        yield {"id": key[1], "source": key[0], "before": left, "after": right, "status": status,
               "added": added, "not_seen": missing}


def compare(previous, current):
    """Return only content changes. An absent observation never implies a deletion."""
    if not previous:
        return None
    if (previous["trade_date"] != current["trade_date"]
            or (datetime.fromisoformat(previous["observed_at"]), previous["id"])
            >= (datetime.fromisoformat(current["observed_at"]), current["id"])):
        raise ValueError("Expected a strictly earlier revision of the same session")
    names = [{s["code"]: s["name"] for s in run["stocks"]} for run in (previous, current)]
    groups = defaultdict(list)
    counts = Counter()
    for change in _evidence(previous["items"], current["items"]):
        item = change["after"] or change["before"]
        groups[item["code"]].append(change)
        counts[change["status"]] += 1
        counts["attribution" if item["kind"] == "attribution" else "news"] += 1
    stocks = []
    for code, changes in sorted(groups.items()):
        changes.sort(key=lambda c: (c["after"] or c["before"]).get("published_at") or "", reverse=True)
        stocks.append({"code": code, "name": names[1].get(code) or names[0].get(code), "changes": changes,
                       "in_previous": code in names[0], "in_current": code in names[1]})
    themes = list(_themes(previous, current))
    return {
        "previous_id": previous["id"], "previous_at": previous["observed_at"],
        "counts": {key: counts[key] for key in ("new", "revised", "not_seen", "attribution", "news")},
        "stocks": stocks, "themes": themes,
        "coverage": {key: [v["sources"].get(key, {}).get("status", "unknown") for v in (previous, current)]
                     for key in ("themes", "news")},
        "pool_changed": names[0].keys() != names[1].keys(),
    }


def build(session, current):
    versions = repo.history(session, day=date.fromisoformat(current["trade_date"]), limit=None)
    # history is newest first, with the run id breaking timestamp ties.
    for i, header in enumerate(versions[:-1]):
        if header["id"] == current["id"]:
            return compare(repo.detail(session, versions[i + 1]["id"]), current)
    return None
