"""What the issue and pull request lists say about each item.

Three questions are answered here, all from what the collector stored: whose
turn it is, what changed since the item was last marked as seen, and whether
it is out of sight. Nothing in here talks to GitHub or to the database; the
caller hands in the rows.
"""
from datetime import datetime, timedelta, timezone

MINE, WAITING = "mine", "waiting"

# the settings that decide what is out of sight and who counts as the owner
HIDDEN_REPOS = "hidden_repos"
HIDDEN_LABELS = "hidden_labels"
MY_LOGINS = "my_logins"


def logins(own: str, extra: str) -> set[str]:
    """Every login that counts as the owner, lower-cased.

    GitHub treats logins case-insensitively, so the comparison has to as well.
    """
    found = {own.strip().lower()} if own else set()
    found |= {name.strip().lower() for name in extra.split(",") if name.strip()}
    return found


def turn(kind: str, row, me: set[str]) -> str:
    """Whose move it is: MINE, WAITING for somebody else, or "" for neither.

    Bot items and drafts are nobody's move. On an item of somebody else's the
    ball is with the owner until the owner has spoken last; on the owner's own
    item it is the other way round. An own item nobody has answered yet is
    not waiting on anyone in particular, so it stays out.
    """
    author = (row["author"] or "").lower()
    last = (row["last_comment_by"] or "").lower()
    is_bot = bool(row["is_bot"]) if kind == "pull" else author.endswith("[bot]")
    if is_bot or (kind == "pull" and row["draft"]):
        return ""
    if author in me:
        if not last:
            return ""
        return WAITING if last in me else MINE
    return WAITING if last in me else MINE


def waiting_since(row) -> str | None:
    """When the current state of play started."""
    return row["last_comment_at"] or row["created_at"]


def is_stale(row, days: int) -> bool:
    if days <= 0 or not row["updated_at"]:
        return False
    return _moment(row["updated_at"]) < datetime.now(timezone.utc) - timedelta(days=days)


def changes(kind: str, row, seen) -> list[tuple]:
    """What differs from the last time the item was marked as seen.

    ("new",) for an item never seen; otherwise any of ("comments", n),
    ("labels_added", names), ("labels_removed", names), ("ready",).
    A seen row without a comment count adopts the first one it meets.
    """
    if seen is None:
        return [("new",)]
    out: list[tuple] = []
    gained = (row["comments"] or 0) - seen["comments"] if seen["comments"] is not None else 0
    if gained > 0:
        out.append(("comments", gained))
    now, before = _labels(row["labels"]), _labels(seen["labels"])
    if now - before:
        out.append(("labels_added", sorted(now - before)))
    if before - now:
        out.append(("labels_removed", sorted(before - now)))
    if kind == "pull" and seen["draft"] and not row["draft"]:
        out.append(("ready",))
    return out


def describe(found: list[tuple], t) -> str:
    """The changes as one line, in the reader's language."""
    parts = []
    for item in found:
        if item[0] == "comments":
            parts.append(t("items.comments.one" if item[1] == 1 else "items.comments.many",
                           n=item[1]))
        elif item[0] == "labels_added":
            parts.append(t("items.labels_added", names=", ".join(item[1])))
        elif item[0] == "labels_removed":
            parts.append(t("items.labels_removed", names=", ".join(item[1])))
        elif item[0] == "ready":
            parts.append(t("items.ready"))
    return " · ".join(parts)


def hidden(row, key, stored: dict, hidden_labels: set[str]) -> bool:
    """Out of sight by its own choice or by one of its labels.

    An item hidden "until something happens" comes back once its updated_at
    moves past the one it had when it was hidden.
    """
    if key in stored:
        until = stored[key]
        if until is None or (row["updated_at"] or "") <= until:
            return True
    return bool(hidden_labels & _labels(row["labels"]))


def _labels(text: str | None) -> set[str]:
    return {name for name in (text or "").split(",") if name}


def _moment(value: str) -> datetime:
    moment = datetime.fromisoformat(str(value).replace("Z", "+00:00"))
    return moment if moment.tzinfo else moment.replace(tzinfo=timezone.utc)


def csv(db, name: str) -> set[str]:
    return {v for v in db.setting(name, "").split(",") if v}


def visible(db, kind: str, hidden_topics: set[str]) -> list:
    """The open items that are not out of sight, for counts and notifications.

    Out of sight means a hidden repository, a hidden topic, a hidden label, or
    hidden by itself. The lists themselves apply the same rules, with the
    option to show everything.
    """
    hidden_repos, hidden_labels = csv(db, HIDDEN_REPOS), csv(db, HIDDEN_LABELS)
    stored = db.hidden_items(kind)
    topics = {r["full_name"]: {t for t in (r["topics"] or "").split(",") if t}
              for r in db.repos()}
    rows = db.pulls() if kind == "pull" else db.issues()
    return [r for r in rows
            if r["full_name"] not in hidden_repos
            and not (topics.get(r["full_name"], set()) & hidden_topics)
            and not hidden(r, (r["full_name"], r["number"]), stored, hidden_labels)]


def summary(db, login: str, hidden_topics: set[str]) -> dict[str, dict[str, int]]:
    """Per repository: how many items wait on the owner, on others, and are unseen."""
    me = logins(login, db.setting(MY_LOGINS, ""))
    out: dict[str, dict[str, int]] = {}
    for kind in ("issue", "pull"):
        seen = db.seen_items(kind)
        for row in visible(db, kind, hidden_topics):
            counts = out.setdefault(row["full_name"], {"mine": 0, "waiting": 0, "unseen": 0})
            state = turn(kind, row, me)
            if state:
                counts[state] += 1
            if changes(kind, row, seen.get((row["full_name"], row["number"]))):
                counts["unseen"] += 1
    return out
