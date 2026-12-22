"""Collects the numbers and writes them away.

Two kinds of run:

* "full"  — once a day. Traffic, referrers, popular paths, release assets,
            issue splits, contributors, commits. The traffic endpoints return
            the last fourteen days in one go, so this also repairs gaps left
            by downtime shorter than two weeks.
* "quick" — hourly. The cheap counters: stars, forks, watchers, downloads.
* "issues" — as often as the settings say, if more often than daily. Only the
            open issues and pull requests: two list calls per repository that
            has any, no search API.
"""
import asyncio
import logging
from collections import Counter
from collections.abc import Awaitable, Callable
from datetime import date, datetime, timedelta, timezone

from . import ha_analytics
from .db import Database
from .github import GitHub, RateLimited

_LOGGER = logging.getLogger(__name__)


class Collector:
    def __init__(self, db: Database, token: str, login: str, star_token: str = ""):
        self.db = db
        self.token = token
        self.login = login
        self.star_token = star_token
        self._lock = asyncio.Lock()
        self.running: str | None = None
        self.pending: str | None = None
        # Awaited after every run, successful or not; must not raise.
        self.after_run: Callable[[], Awaitable[None]] | None = None

    async def _refresh(self, github: GitHub) -> int:
        """Store the repository list, following any repository that was renamed.

        A row from before ids were stored has none, and a renamed repository
        no longer shows up under its old name. GitHub redirects that name to
        the repository though, so asking for it yields the id to match on.
        """
        repos = await github.repos()
        listed = {repo["full_name"] for repo in repos}
        for name in self.db.without_id():
            if name in listed:
                continue
            found = await github.repo(name)
            if found:
                self.db.set_repo_id(name, found["id"])
        for repo in repos:
            self.db.upsert_repo(_repo_row(repo))
        return len(repos)

    async def discover(self) -> int:
        """Refresh the repository list without touching any statistics."""
        github = GitHub(self.token, self.login, star_token=self.star_token)
        try:
            return await self._refresh(github)
        finally:
            await github.aclose()

    async def run(self, kind: str = "full") -> dict:
        """Collect, or queue the request if a collection is already running.

        The hourly schedule and a button press can easily land at the same
        time. Dropping the second one silently is the wrong answer — pressing
        "collect now" and having nothing happen is indistinguishable from a
        broken button. So the request waits its turn instead, and a full run
        outranks a quick one, since it covers everything the quick one does.
        """
        if self._lock.locked():
            if kind == "full" or self.pending is None:
                self.pending = kind
            _LOGGER.info("A collection is running; %s queued behind it", kind)
            return {"queued": kind}

        result = None
        while kind:
            result, kind = await self._run_once(kind)
            if kind:
                _LOGGER.info("Starting the queued %s collection", kind)
        return result

    async def _run_once(self, kind: str) -> tuple[dict, str | None]:
        """Run once and hand back whatever queued up meanwhile.

        Taking the queue while still holding the lock matters: released
        first, a request arriving in that gap would start a second run
        alongside this one.
        """
        async with self._lock:
            self.running = kind
            started = self.db.start_run(kind)
            github = GitHub(self.token, self.login, star_token=self.star_token)
            done, note, ok = 0, "", True
            try:
                await self._refresh(github)

                tracked = self.db.repos(tracked_only=True)
                installs = await ha_analytics.fetch() if kind == "full" else {}

                for row in tracked:
                    try:
                        await self._one(github, row, kind, installs)
                        done += 1
                    except RateLimited as err:
                        ok, note = False, str(err)
                        _LOGGER.warning("Stopping early: %s", err)
                        break
                    except Exception as err:               # noqa: BLE001
                        note = f"{row['full_name']}: {err}"
                        _LOGGER.exception("Failed on %s", row["full_name"])
            except Exception as err:                       # noqa: BLE001
                ok, note = False, str(err)
                _LOGGER.exception("Collection failed")
            finally:
                await github.aclose()
                self.db.finish_run(started, done, ok, note)
                self.running = None

            if self.after_run is not None:
                await self.after_run()

            queued, self.pending = self.pending, None
            return {"kind": kind, "repos": done, "ok": ok, "note": note}, queued

    async def _one(self, github: GitHub, row, kind: str, installs: dict) -> None:
        full_name = row["full_name"]
        repo = await github.repo(full_name)
        if not repo:
            return

        if kind == "issues":
            await self._issues_only(github, full_name, repo)
            return

        values = {
            "stars": repo.get("stargazers_count", 0),
            "forks": repo.get("forks_count", 0),
            "watchers": repo.get("subscribers_count", 0),
            "size_kb": repo.get("size", 0),
        }

        releases = await github.releases(full_name)
        tags = {_normalise(r.get("tag_name", "")) for r in releases}
        assets = []
        downloads = 0
        for release in releases:
            for asset in release.get("assets", []):
                downloads += asset.get("download_count", 0)
                assets.append((release.get("tag_name", "?"), asset["name"],
                               asset.get("download_count", 0),
                               release.get("published_at")))
        values["releases"] = len(releases)
        values["downloads"] = downloads
        if assets:
            self.db.write_assets(full_name, assets)

        if kind == "full":
            values.update(await github.issue_counts(full_name))
            values["contributors"] = await github.contributors(full_name)
            values["commits"] = await github.commit_count(full_name)

            for metric, points in (("views", await github.views(full_name)),
                                   ("clones", await github.clones(full_name))):
                if points:
                    self.db.write_daily(full_name, metric,
                                        [(day, count) for day, count, _u in points])
                    self.db.write_daily(full_name, f"{metric}_unique",
                                        [(day, uniques) for day, _c, uniques in points])

            referrers = await github.referrers(full_name)
            if referrers:
                self.db.write_referrers(full_name, referrers)
            paths = await github.paths(full_name)
            if paths:
                self.db.write_paths(full_name, paths)

            await self._star_history(github, full_name, repo)
            values.update(await self._ci(github, full_name))

            # Only ask when the count says there is something to list.
            issues = await github.open_issues(full_name) if values.get("open_issues") else []
            pulls = await github.open_pulls(full_name) if values.get("open_prs") else []
            await self._sync_items(github, full_name, issues, pulls)

            # Read on every full run: an integration can change its domain.
            # A failed lookup keeps what is already known.
            domain = row["ha_domain"]
            former = [d for d in (row["ha_former_domains"] or "").split(",") if d]
            found = await ha_analytics.domain_for(github, full_name)
            if found and found != domain:
                self.db.set_ha_domain(full_name, found)
                former = [d for d in [*former, domain] if d and d != found]
                domain = found
            if domain:
                self._installs(full_name, installs.get(domain),
                               [installs[d] for d in former if d in installs],
                               tags, values)
        else:
            previous = self.db.latest_snapshot(full_name)
            if previous:
                for key in ("open_issues", "open_prs", "closed_issues", "merged_prs",
                            "contributors", "commits", "ha_installs",
                            "ha_installs_total",
                            "ci_runs", "ci_success", "ci_rate", "ci_seconds", "ci_last"):
                    values[key] = previous[key]

        self.db.write_snapshot(full_name, values)

    async def _issues_only(self, github: GitHub, full_name: str, repo: dict) -> None:
        """Refresh what is open, and nothing else.

        GitHub's own count lumps pull requests in with the issues, but it is
        zero exactly when both lists are empty, which is the one case worth
        skipping the calls for. Otherwise the lists are fetched and counted.
        Everything else in the new snapshot is carried over from the last one.
        """
        previous = self.db.latest_snapshot(full_name)
        if not previous:
            return                      # nothing to carry over yet; the full run starts it

        if repo.get("open_issues_count", 0):
            issues = await github.open_issues(full_name)
            pulls = await github.open_pulls(full_name)
        else:
            issues, pulls = [], []
        await self._sync_items(github, full_name, issues, pulls)

        values = {key: previous[key] for key in previous.keys()
                  if key not in ("full_name", "taken_at")}
        values["open_issues"] = len(issues)
        values["open_prs"] = len(pulls)
        self.db.write_snapshot(full_name, values)

    async def _sync_items(self, github: GitHub, full_name: str,
                          issues: list[dict], pulls: list[dict]) -> None:
        """Store the open lists, and read the comments of what changed.

        Reading them costs a call or three per item, so only the ones touched
        since last time are read. A failure on one item leaves it to be tried
        again next run; the list itself is stored regardless.
        """
        for kind, rows in (("issue", issues), ("pull", pulls)):
            pull = kind == "pull"
            found: dict[int, dict] = {}
            for number in self.db.items_to_check(kind, full_name, rows):
                row = next(r for r in rows if r["number"] == number)
                if not pull and not row.get("comments"):
                    found[number] = {"count": 0, "last_at": None, "last_by": None}
                    continue
                try:
                    found[number] = await github.activity(full_name, number, pull)
                except RateLimited:
                    raise
                except Exception:                           # noqa: BLE001
                    _LOGGER.exception("Could not read the comments of %s#%s",
                                      full_name, number)
            for number in self.db.sync_items(kind, full_name, rows, found):
                try:
                    state, when = await github.ended(full_name, number, pull)
                except RateLimited:
                    raise
                except Exception:                           # noqa: BLE001
                    _LOGGER.exception("Could not look up %s#%s", full_name, number)
                    continue
                self.db.mark_ended(kind, full_name, number, state, when)
            if pull:
                await self._pull_details(github, full_name, rows)

    async def _pull_details(self, github: GitHub, full_name: str, rows: list[dict]) -> None:
        """Checks and mergeability, for the pull requests that are due.

        Runs after the list is stored, since the figures belong to the stored
        row. One failing pull request does not hold up the others.
        """
        for number in self.db.pulls_to_detail(full_name, rows):
            row = next(r for r in rows if r["number"] == number)
            try:
                found = await github.pull_details(full_name, number)
            except RateLimited:
                raise
            except Exception:                               # noqa: BLE001
                _LOGGER.exception("Could not read the checks of %s#%s", full_name, number)
                continue
            if found:
                self.db.set_pull_details(full_name, number, found["ci"],
                                         found["mergeable_state"], row.get("updated_at"))

    def _installs(self, full_name: str, entry: dict | None, former: list[dict],
                  tags: set, values: dict) -> None:
        """Split the reported installations into ours and everybody else's.

        An integration domain belongs to whoever ships it, not to a
        repository. A project continuing somebody else's work — or sharing a
        domain with a predecessor — sees their users in the total. The
        versions tell them apart: only the ones released here are ours.

        From a domain the integration has left, only our versions are taken:
        whoever else is still on it has nothing to do with this repository.
        """
        if not entry and not former:
            return

        counts: Counter = Counter(entry.get("versions", {}) if entry else {})
        total = entry.get("total", 0) if entry else 0
        for old in former:
            for version, count in old.get("versions", {}).items():
                if _normalise(version) in tags:
                    counts[version] += count
                    total += count

        rows = [(version, count, _normalise(version) in tags)
                for version, count in counts.items()]
        mine = sum(count for _v, count, is_mine in rows if is_mine)

        # No release of ours shows up: either the versions cannot be matched
        # or nobody runs this build yet. Reporting the whole domain would be
        # claiming other people's users, so it is kept separate.
        values["ha_installs"] = mine
        values["ha_installs_total"] = total

        # Written even when empty, so versions of a domain left behind go away.
        self.db.write_ha_versions(full_name, rows)
        if mine:
            self.db.write_daily(full_name, "ha_installs",
                                [(date.today().isoformat(), mine)])

    async def _ci(self, github: GitHub, full_name: str) -> dict:
        """Success rate and duration of the workflow runs.

        Only finished runs count: a run still in progress has no conclusion
        and would otherwise drag the rate down for no reason.
        """
        runs = await github.workflow_runs(full_name)
        finished = [r for r in runs if r.get("conclusion")]
        if not finished:
            return {}

        good = [r for r in finished if r["conclusion"] == "success"]
        seconds = []
        for run in finished:
            started, ended = run.get("run_started_at"), run.get("updated_at")
            if not started or not ended:
                continue
            try:
                delta = (datetime.fromisoformat(ended.replace("Z", "+00:00"))
                         - datetime.fromisoformat(started.replace("Z", "+00:00")))
            except ValueError:
                continue
            if 0 < delta.total_seconds() < 86400:
                seconds.append(delta.total_seconds())

        per_day = Counter(r["created_at"][:10] for r in finished)
        failures = Counter(r["created_at"][:10] for r in finished
                           if r["conclusion"] != "success")
        self.db.write_daily(full_name, "ci_runs", sorted(per_day.items()))
        if failures:
            self.db.write_daily(full_name, "ci_failures", sorted(failures.items()))

        return {
            "ci_runs": len(finished),
            "ci_success": len(good),
            "ci_rate": round(len(good) / len(finished) * 100),
            "ci_seconds": round(sum(seconds) / len(seconds)) if seconds else None,
            "ci_last": finished[0]["conclusion"],
        }

    async def _star_history(self, github: GitHub, full_name: str, repo: dict) -> None:
        """Rebuild the star curve from the dates GitHub keeps per stargazer."""
        if repo.get("stargazers_count", 0) == 0:
            return
        existing = self.db.series(full_name, "stars_total", days=36500)
        if existing and len(existing) > 1:
            latest = existing[-1]["value"]
            if latest == repo["stargazers_count"]:
                return

        dates = await github.stargazer_dates(full_name)
        if not dates:
            return
        per_day = Counter(dates)
        running, points = 0, []
        start = min(per_day)
        today = date.today()
        day = date.fromisoformat(start)
        while day <= today:
            running += per_day.get(day.isoformat(), 0)
            points.append((day.isoformat(), running))
            day += timedelta(days=1)
        self.db.write_daily(full_name, "stars_total", points)


def _normalise(version: str) -> str:
    """Compare a release tag with a version string from the analytics.

    Tags carry a leading v often enough that ignoring it is worth more than
    being strict: v2.1.1 and 2.1.1 are the same release.
    """
    return (version or "").strip().lstrip("vV")


def _repo_row(repo: dict) -> dict:
    return {
        "id": repo["id"],
        "full_name": repo["full_name"],
        "name": repo["name"],
        "description": repo.get("description"),
        "private": 1 if repo.get("private") else 0,
        "fork": 1 if repo.get("fork") else 0,
        "archived": 1 if repo.get("archived") else 0,
        "language": repo.get("language"),
        "license": (repo.get("license") or {}).get("spdx_id"),
        "topics": ",".join(repo.get("topics") or []),
        "homepage": repo.get("homepage"),
        "created_at": repo.get("created_at"),
        "pushed_at": repo.get("pushed_at"),
    }
