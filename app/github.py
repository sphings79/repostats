"""Everything this dashboard reads out of the GitHub API.

Only the REST API is used, with a personal access token. Traffic and clone
figures need one — they are private to the repository owner — which is the
reason the collector runs server-side instead of in the browser.
"""
import asyncio
import logging
from datetime import datetime, timezone
from typing import Any

import httpx

_LOGGER = logging.getLogger(__name__)

API = "https://api.github.com"
PER_PAGE = 100
# Seconds to wait between the three attempts at a request that got no answer.
CONNECT_RETRY_PAUSES = (2, 5)


class RateLimited(Exception):
    """Raised when the API asks us to come back later."""


class GitHub:
    def __init__(self, token: str, login: str, timeout: float = 30.0,
                 star_token: str = ""):
        self.login = login
        self._star_token = star_token
        self._public: httpx.AsyncClient | None = None
        self._client = httpx.AsyncClient(
            base_url=API,
            timeout=timeout,
            follow_redirects=True,   # a renamed repository answers with a 301
            headers={
                "Authorization": f"Bearer {token}",
                "Accept": "application/vnd.github+json",
                "X-GitHub-Api-Version": "2022-11-28",
                "User-Agent": "repostats",
            },
        )

    async def aclose(self) -> None:
        await self._client.aclose()
        if self._public is not None:
            await self._public.aclose()

    def _star_client(self) -> httpx.AsyncClient | None:
        """A client for the stargazers endpoint, if a token for it exists.

        GitHub refuses fine-grained tokens there, over REST and GraphQL alike,
        and the endpoint is not open to anonymous callers either. A classic
        token with the public_repo scope is what it accepts; it is kept apart
        from the main token so the one that reads private repositories does
        not have to grow write access to public ones.
        """
        if not self._star_token:
            return None
        if self._public is None:
            self._public = httpx.AsyncClient(
                base_url=API,
                timeout=30.0,
                headers={
                    "Authorization": f"Bearer {self._star_token}",
                    "Accept": "application/vnd.github+json",
                    "X-GitHub-Api-Version": "2022-11-28",
                    "User-Agent": "repostats",
                },
            )
        return self._public

    async def _send(self, client: httpx.AsyncClient, path: str,
                    params: dict | None = None,
                    headers: dict | None = None) -> httpx.Response:
        """One GET, tried again when the connection itself fails.

        A transport error means no answer came back at all — name resolution,
        a refused or dropped connection, a timeout. Those are worth a few more
        tries; an HTTP error status is an answer and is left to the caller.
        """
        for pause in CONNECT_RETRY_PAUSES + (None,):
            try:
                return await client.get(path, params=params, headers=headers)
            except httpx.TransportError as err:
                if pause is None:
                    raise
                _LOGGER.warning("Request to %s failed (%s), retrying in %ss",
                                path, err or type(err).__name__, pause)
                await asyncio.sleep(pause)
        raise RuntimeError("unreachable")

    async def _get(self, path: str, **params) -> Any:
        """One request, with a polite retry when the rate limit is hit."""
        for attempt in range(3):
            response = await self._send(self._client, path, params or None)

            if response.status_code == 403 and "rate limit" not in response.text.lower():
                # A token without this particular permission — the rest of the
                # run is still worth finishing.
                _LOGGER.debug("No access to %s", path)
                return None

            if response.status_code == 403 and "rate limit" in response.text.lower():
                reset = int(response.headers.get("x-ratelimit-reset", "0"))
                wait = max(reset - int(datetime.now(timezone.utc).timestamp()), 1)
                if wait > 900 or attempt == 2:
                    raise RateLimited(f"rate limited for another {wait}s")
                _LOGGER.warning("Rate limited, waiting %ss", wait)
                await asyncio.sleep(wait)
                continue

            # A repository can simply have no traffic data yet, and forks
            # report no contributor list; neither is worth failing a run over.
            if response.status_code in (204, 404, 409):
                return None

            response.raise_for_status()
            return response.json()
        return None

    async def _paged(self, path: str, **params) -> list[dict]:
        out: list[dict] = []
        page = 1
        while True:
            batch = await self._get(path, per_page=PER_PAGE, page=page, **params)
            if not batch:
                break
            out.extend(batch)
            if len(batch) < PER_PAGE:
                break
            page += 1
            if page > 50:            # a safety net, not a real limit
                break
        return out

    # ---- repositories ----------------------------------------------------

    async def repos(self) -> list[dict]:
        """Every repository the token can see for this account."""
        raw = await self._paged("/user/repos", affiliation="owner", sort="full_name")
        return [r for r in raw if r["owner"]["login"].lower() == self.login.lower()]

    async def repo(self, full_name: str) -> dict | None:
        return await self._get(f"/repos/{full_name}")

    # ---- counters --------------------------------------------------------

    async def issue_counts(self, full_name: str) -> dict:
        """Issues and pull requests, split apart.

        GitHub counts pull requests as issues in `open_issues_count`, so the
        number on the repository object is not what a person means by "open
        issues". The search API gives the honest split.
        """
        out = {}
        for key, query in (
            ("open_issues", f"repo:{full_name} is:issue is:open"),
            ("closed_issues", f"repo:{full_name} is:issue is:closed"),
            ("open_prs", f"repo:{full_name} is:pr is:open"),
            ("merged_prs", f"repo:{full_name} is:pr is:merged"),
        ):
            result = await self._get("/search/issues", q=query, per_page=1)
            out[key] = (result or {}).get("total_count", 0)
            await asyncio.sleep(2.2)   # the search API allows 30 requests a minute
        return out

    async def contributors(self, full_name: str) -> int:
        rows = await self._get(f"/repos/{full_name}/contributors", per_page=1, anon="true")
        if rows is None:
            return 0
        return len(await self._paged(f"/repos/{full_name}/contributors", anon="true"))

    async def commit_count(self, full_name: str) -> int:
        """Total commits on the default branch, read from the Link header."""
        response = await self._send(
            self._client, f"/repos/{full_name}/commits", {"per_page": 1})
        if response.status_code != 200:
            return 0
        link = response.headers.get("link", "")
        for part in link.split(","):
            if 'rel="last"' in part:
                page = part.split("page=")[-1].split(">")[0].split("&")[0]
                if page.isdigit():
                    return int(page)
        return len(response.json() or [])

    # ---- traffic (owner only) -------------------------------------------

    async def views(self, full_name: str) -> list[tuple[str, int, int]]:
        data = await self._get(f"/repos/{full_name}/traffic/views")
        return _traffic_points(data)

    async def clones(self, full_name: str) -> list[tuple[str, int, int]]:
        data = await self._get(f"/repos/{full_name}/traffic/clones")
        return _traffic_points(data)

    async def referrers(self, full_name: str) -> list[dict]:
        return await self._get(f"/repos/{full_name}/traffic/popular/referrers") or []

    async def paths(self, full_name: str) -> list[dict]:
        return await self._get(f"/repos/{full_name}/traffic/popular/paths") or []

    # ---- releases and history -------------------------------------------

    async def releases(self, full_name: str) -> list[dict]:
        return await self._paged(f"/repos/{full_name}/releases")

    async def stargazer_dates(self, full_name: str, cap: int = 3000) -> list[str]:
        """When each star was given.

        This is the one history GitHub hands out retroactively, so a fresh
        install can draw a star curve that reaches back years instead of
        starting flat at today.
        """
        out: list[str] = []
        page = 1
        client = self._client
        headers = {"Accept": "application/vnd.github.star+json"}

        while len(out) < cap:
            response = await self._send(
                client, f"/repos/{full_name}/stargazers",
                {"per_page": PER_PAGE, "page": page}, headers)
            if response.status_code in (401, 403) and client is self._client:
                fallback = self._star_client()
                if fallback is None:
                    _LOGGER.info(
                        "No star history: this token may not read stargazers. "
                        "Set GITHUB_TOKEN_STARS to a classic token with the "
                        "public_repo scope to get the curve back to the first "
                        "star.")
                    break
                client = fallback
                response = await self._send(
                    client, f"/repos/{full_name}/stargazers",
                    {"per_page": PER_PAGE, "page": page}, headers)
            if response.status_code != 200:
                if page == 1:
                    _LOGGER.info(
                        "No star history for %s: the stargazers endpoint "
                        "answered %s. A classic token with the public_repo "
                        "scope in GITHUB_TOKEN_STARS is what it accepts.",
                        full_name, response.status_code)
                break
            batch = response.json() or []
            out.extend(row["starred_at"][:10] for row in batch if "starred_at" in row)
            if len(batch) < PER_PAGE:
                break
            page += 1
        return out

    async def fork_dates(self, full_name: str, cap: int = 1000) -> list[str]:
        rows = await self._paged(f"/repos/{full_name}/forks", sort="oldest")
        return [r["created_at"][:10] for r in rows[:cap]]

    async def open_issues(self, full_name: str) -> list[dict]:
        """Open issues without the pull requests GitHub mixes in."""
        rows = await self._paged(f"/repos/{full_name}/issues", state="open")
        return [r for r in rows if "pull_request" not in r]

    async def open_pulls(self, full_name: str) -> list[dict]:
        return await self._paged(f"/repos/{full_name}/pulls", state="open")

    async def activity(self, full_name: str, number: int, pull: bool) -> dict:
        """What people have said on an item, and who spoke last.

        Bots are counted but never taken as the last voice: a stale bot or a
        CI comment says nothing about whose turn it is. A pull request also
        has reviews and comments on the diff, which an issue lacks.
        """
        base = f"/repos/{full_name}"
        sources = [await self._paged(f"{base}/issues/{number}/comments")]
        if pull:
            sources.append([r for r in await self._paged(f"{base}/pulls/{number}/reviews")
                            if r.get("state") != "PENDING"])
            sources.append(await self._paged(f"{base}/pulls/{number}/comments"))
        count, last = 0, (None, None)
        review = _review_state(sources[1]) if pull else None
        for rows in sources:
            for row in rows:
                count += 1
                user = row.get("user") or {}
                when = row.get("created_at") or row.get("submitted_at")
                if not when or not user.get("login") or user.get("type") == "Bot":
                    continue
                if last[0] is None or when > last[0]:
                    last = (when, user["login"])
        found = {"count": count, "last_at": last[0], "last_by": last[1]}
        if pull:
            found["review"] = review
        return found

    async def pull_details(self, full_name: str, number: int) -> dict | None:
        """Mergeability and the state of the checks on the head commit."""
        pr = await self._get(f"/repos/{full_name}/pulls/{number}")
        if not pr:
            return None
        sha = (pr.get("head") or {}).get("sha")
        return {"mergeable_state": pr.get("mergeable_state") or "unknown",
                "ci": await self._checks(full_name, sha) if sha else ""}

    async def _checks(self, full_name: str, sha: str) -> str:
        """success, failure, pending, or "" when nothing reports on the commit.

        Both kinds of reporter are read: check runs (GitHub Actions and most
        apps) and the older commit statuses. A token without the permission
        for one of them simply leaves it out.
        """
        states = []
        runs = ((await self._get(f"/repos/{full_name}/commits/{sha}/check-runs",
                                 per_page=PER_PAGE)) or {}).get("check_runs", [])
        for run in runs:
            if run.get("status") != "completed":
                states.append("pending")
            elif run.get("conclusion") in ("success", "neutral", "skipped"):
                states.append("success")
            else:
                states.append("failure")
        status = await self._get(f"/repos/{full_name}/commits/{sha}/status")
        if status and status.get("total_count"):
            states.append({"success": "success", "pending": "pending"}.get(
                status.get("state"), "failure"))
        if "failure" in states:
            return "failure"
        if "pending" in states:
            return "pending"
        return "success" if states else ""

    async def ended(self, full_name: str, number: int, pull: bool) -> tuple[str, str | None]:
        """How a vanished item ended, and when: closed, or merged."""
        row = await self._get(f"/repos/{full_name}/{'pulls' if pull else 'issues'}/{number}")
        if not row:
            return "closed", None
        if pull and row.get("merged_at"):
            return "merged", row["merged_at"]
        return "closed", row.get("closed_at")

    async def workflow_runs(self, full_name: str, limit: int = 100) -> list[dict]:
        """The most recent workflow runs, for the CI figures."""
        data = await self._get(f"/repos/{full_name}/actions/runs",
                               per_page=min(limit, PER_PAGE))
        return (data or {}).get("workflow_runs", [])

    async def rate_limit(self) -> dict:
        data = await self._get("/rate_limit")
        return (data or {}).get("resources", {})


def _review_state(reviews: list[dict]) -> str:
    """changes, approved or "": what the latest decision of each reviewer adds up to.

    A comment is no decision and leaves an earlier one standing; a dismissed
    review takes its reviewer's decision back.
    """
    decided: dict[str, str] = {}
    for review in sorted(reviews, key=lambda r: r.get("submitted_at") or ""):
        who = (review.get("user") or {}).get("login")
        state = review.get("state")
        if not who:
            continue
        if state in ("APPROVED", "CHANGES_REQUESTED"):
            decided[who] = state
        elif state == "DISMISSED":
            decided.pop(who, None)
    if "CHANGES_REQUESTED" in decided.values():
        return "changes"
    return "approved" if decided else ""


def _traffic_points(data: dict | None) -> list[tuple[str, int, int]]:
    if not data:
        return []
    return [(row["timestamp"][:10], row["count"], row["uniques"])
            for row in data.get("views", data.get("clones", []))]
