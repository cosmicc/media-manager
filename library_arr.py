"""Narrow Sonarr/Radarr v3 client and exact library ownership reconciliation."""

from collections import Counter, defaultdict
import http.client
import json
from pathlib import Path
import re
import urllib.parse

from library_files import clean, require

MOVIE = "movies"
TV = "tv_shows"


def positive(value):
    """Never turn a missing identifier into an unscoped Arr command."""
    require(type(value) is int and value > 0, "Invalid Arr identifier")
    return value


def normalized(text):
    """Title matching permits punctuation changes but never edit distance."""
    return re.sub(r"[\W_]+", "", text.casefold())


def title_year(folder):
    """Extract an explicit terminal release year, ignoring optional external ID tags."""
    match = re.fullmatch(
        r"(.+?)[ ._-]+[\[(]?((?:19|20)\d\d)[\])]?\s*(?:[\[{](?:tmdb|tvdb)-\d+[\]}])?",
        folder,
        re.I,
    )
    return (match[1], int(match[2])) if match else (folder, None)


def episode_numbers(stem):
    """Return every episode in an unambiguous SxxEyy[Ezz] or 1x02 filename."""
    found = list(
        re.finditer(
            r"(?i)(?<![a-z0-9])(?:s(\d{1,3})((?:e\d{1,4})+)|(\d{1,2})x(\d{1,3}))(?![a-z0-9])",
            stem,
        )
    )
    if len(found) != 1 or re.match(
        r"[-– ]+e?\d{1,3}(?!\d)", stem[found[0].end() :], re.I
    ):
        return set()
    m = found[0]
    if re.match(r"(?i)^[ ._+,&–-]+(?:e|ep|episode)\s*\d+", stem[m.end() :]):
        return set()
    season = int(m[1] or m[3])
    numbers = re.findall(r"\d+", m[2] or m[4])
    return {(season, int(n)) for n in numbers}


class Arr:
    """Use fixed configured origins with no redirects or credentials in URLs."""

    def __init__(self, kind, settings):
        self.kind = kind
        self.route = "movie" if kind == MOVIE else "series"
        self.external = "tmdbId" if kind == MOVIE else "tvdbId"
        self.settings = settings
        self.url = urllib.parse.urlsplit(settings["url"])
        require(
            self.url.scheme in ("https", "http")
            and self.url.hostname
            and not (
                self.url.username
                or self.url.password
                or self.url.query
                or self.url.fragment
            )
            and "@" not in self.url.netloc
            and settings["key"].isalnum(),
            "Invalid Arr endpoint or API key",
        )
        self.root = Path(settings.get("root", "/"))

    def request(self, route, body=None, **params):
        """Limit response size and suppress private remote error bodies."""
        conn_type = (
            http.client.HTTPSConnection
            if self.url.scheme == "https"
            else http.client.HTTPConnection
        )
        conn = conn_type(self.url.hostname, self.url.port, timeout=20)
        try:
            path = self.url.path.rstrip("/") + "/api/v3/" + route
            if params:
                path += "?" + urllib.parse.urlencode(params)
            conn.request(
                "GET" if body is None else "POST",
                path,
                json.dumps(body) if body is not None else None,
                {"X-Api-Key": self.settings["key"], "Content-Type": "application/json"},
            )
            reply = conn.getresponse()
            require(
                reply.status in (200, 201, 202),
                "Arr request failed (HTTP %s)" % reply.status,
            )
            limit = 128 * 1024 * 1024
            raw = reply.read(limit + 1)
            require(len(raw) <= limit, "Oversized Arr response")
            return json.loads(raw)
        finally:
            conn.close()

    def relative(self, path):
        """Map only an enrolled Arr root to its matching OMV source."""
        return str(clean(str(Path(path).relative_to(self.root))))

    def available(self):
        """Validate the saved root and profile IDs before acting."""
        require(
            any(
                Path(r["path"]) == self.root and r.get("accessible", True) is True
                for r in self.request("rootfolder")
            ),
            "Arr library root unavailable",
        )
        require(
            any(
                r["id"] == self.settings["profile"]
                for r in self.request("qualityprofile")
            ),
            "Selected quality profile unavailable",
        )

    def queued(self):
        """Protect whole titles during downloads, imports and ambiguous queue entries."""
        items = set()
        for page in range(1, 101):
            data = self.request("queue", page=page, pageSize=250)
            require(
                type(data["totalRecords"]) is int
                and data["totalRecords"] >= 0
                and isinstance(data["records"], list)
                and len(data["records"])
                == min(250, data["totalRecords"] - (page - 1) * 250),
                "Incomplete Arr queue page",
            )
            for row in data["records"]:
                items.add(positive(row.get(self.route + "Id")))
            if page * 250 >= data["totalRecords"]:
                return items
        raise ValueError("Arr queue too large to certify")

    def details(self, row):
        """Return associated files and episodes from fresh Arr records."""
        ident = positive(row["id"])
        if self.kind == MOVIE:
            files = [row["movieFile"]] if row.get("movieFile") else []
            require(bool(files) == row.get("hasFile", bool(files)))
            return files, []
        files = self.request("episodefile", seriesId=ident)
        episodes = self.request("episode", seriesId=ident)
        require(isinstance(files, list) and isinstance(episodes, list))
        return files, episodes

    def command(self, name, **params):
        """Return a tracked, targeted command ID."""
        return positive(self.request("command", {"name": name, **params})["id"])

    def rescan(self, ident):
        """Refresh only the title changed by this worker."""
        return self.command(
            "RescanMovie" if self.kind == MOVIE else "RescanSeries",
            **{self.route + "Id": positive(ident)}
        )

    def register(self, folder, expected):
        """Revalidate the external identity and path immediately before adding a title."""
        current = self.request(self.route)
        if any(
            row[self.external] == expected or Path(row["path"]) == self.root / folder
            for row in current
        ):
            return False
        match = self.lookup(folder)
        require(match and match[self.external] == expected)
        # Keep the app's lookup monitoring policy. Never request a library-wide search.
        payload = {
            k: match[k]
            for k in (
                "title",
                self.external,
                "year",
                "titleSlug",
                "images",
                "seasons",
                "seriesType",
                "monitored",
                "seasonFolder",
            )
            if k in match
        }
        payload.update(
            path=str(self.root / folder),
            rootFolderPath=str(self.root),
            qualityProfileId=positive(self.settings["profile"]),
            addOptions=(
                {"searchForMovie": False}
                if self.kind == MOVIE
                else {
                    "searchForMissingEpisodes": False,
                    "searchForCutoffUnmetEpisodes": False,
                }
            ),
        )
        row = self.request(self.route, payload)
        require(row[self.external] == expected and self.relative(row["path"]) == folder)
        self.rescan(row["id"])
        return True

    def lookup(self, folder):
        """Auto-register only an exact, unique lookup with adequate distinguishing evidence."""
        title, year = title_year(folder)
        tag = re.search(r"(?i)[\[{](tmdb|tvdb)-(\d+)[\]}]$", folder)
        if tag and tag[1].lower() != self.external[:-2]:
            return None
        if not year and self.kind == MOVIE:
            return None
        rows = self.request(self.route + "/lookup", term=title.replace(".", " "))
        exact = [
            row
            for row in rows
            if normalized(row["title"]) == normalized(title)
            and (not year or row.get("year") == year)
            and (not tag or row[self.external] == int(tag[2]))
        ]
        if len(exact) == 1 and positive(exact[0][self.external]):
            return exact[0]
        return None


class Index:
    """Reconcile every observed path with Arr IDs, editions and episode coverage."""

    def __init__(self, api, check):
        self.api = api
        self.kind = api.kind
        self.folders = {}
        self.external = {}
        self.titles = {}
        self.managed = {}
        self.episodes = {}
        self.coverage = defaultdict(set)
        self.by_number = {}
        self.files = {}
        self.alias = {}
        self.registrations = {}
        self.busy = api.queued()
        api.available()
        for row in api.request(api.route):
            check()
            ident = positive(row["id"])
            external = positive(row[api.external])
            require(external not in self.external)
            self.external[external] = ident
            if not Path(row["path"]).is_relative_to(api.root):
                continue
            folder = api.relative(row["path"])
            require(len(Path(folder).parts) == 1 and folder not in self.folders)
            self.folders[folder] = ident
            self.titles[ident] = row
            files, episodes = api.details(row)
            local = {}
            for media in files:
                path = (
                    api.relative(media["path"])
                    if media.get("path")
                    else str(clean(folder + "/" + media["relativePath"]))
                )
                require(path.startswith(folder + "/") and path not in self.managed)
                self.managed[path] = ident
                self.files[path] = positive(media["id"])
                local[media["id"]] = path
            for ep in episodes:
                eid = positive(ep["id"])
                key = (ident, ep["seasonNumber"], ep["episodeNumber"])
                require(
                    ep["seriesId"] == ident
                    and key not in self.by_number
                    and eid not in self.episodes
                )
                self.episodes[eid] = ep
                self.by_number[key] = eid
                if ep.get("episodeFileId"):
                    self.coverage[local[ep["episodeFileId"]]].add(eid)

    def identify(self, items, check):
        """Match unmanaged or duplicate title folders separately from episode matching."""
        groups = defaultdict(list)
        for f in items:
            path = Path(f.path)
            if len(path.parts) >= 2 and f.category == "video":
                groups[path.parts[0]].append(f)
        for folder, files in groups.items():
            if folder in self.folders:
                continue
            check()
            title, year = title_year(folder)
            local = [
                r
                for r in self.titles.values()
                if year
                and r["year"] == year
                and normalized(r["title"]) == normalized(title)
            ]
            match = (
                local[0]
                if len(local) == 1 and not re.search(r"(tmdb|tvdb)-", folder, re.I)
                else self.api.lookup(folder)
            )
            if not match:
                continue
            external = match[self.api.external]
            if external in self.external:
                ident = self.external[external]
                if ident in self.titles:
                    self.alias[folder] = ident
            elif all(f.stable for f in files) and (
                self.kind != MOVIE or len(files) == 1
            ):
                self.registrations[folder] = external
        # Never let the first of two equally plausible unmanaged folders win.
        counts = Counter(self.registrations.values())
        self.registrations = {
            k: v for k, v in self.registrations.items() if counts[v] == 1
        }

    def owner(self, path):
        """Associate only files below recognized, enrolled title directories."""
        parts = Path(path).parts
        if len(parts) > 1:
            return self.folders.get(parts[0], self.alias.get(parts[0]))

    def links(self, path):
        """Prefer explicit Sonarr associations and reject uncertain multi-episode parses."""
        if path in self.managed:
            return self.coverage[path]
        stem = Path(path).stem
        # Do not infer that a misplaced episode belongs to the enclosing series.
        prefix = re.split(r"(?i)(?<![a-z0-9])(?:s\d+e\d+|\d+x\d+)", stem, maxsplit=1)[0]
        owner = self.owner(path)
        if not owner:
            return set()
        title = self.titles[owner]
        if normalized(prefix) not in (
            "",
            normalized(title["title"]),
            normalized(title["title"] + str(title.get("year", ""))),
        ):
            return set()
        nums = episode_numbers(stem)
        linked = {self.by_number.get((self.owner(path), s, e)) for s, e in nums}
        return linked if None not in linked else set()

    def fresh(self, ident):
        """Reject stale title, path, queue or file mappings before quarantine."""
        row = self.api.request(self.api.route + "/" + str(positive(ident)))
        original = self.titles[ident]
        require(
            row["id"] == ident
            and row[self.api.external] == original[self.api.external]
            and row["path"] == original["path"]
            and ident not in self.api.queued()
        )
        files, episodes = self.api.details(row)
        latest = {
            (
                self.api.relative(f["path"])
                if f.get("path")
                else self.api.relative(row["path"]) + "/" + f["relativePath"]
            ): f["id"]
            for f in files
        }
        require(
            latest == {p: self.files[p] for p, i in self.managed.items() if i == ident}
        )
        require(
            {e["id"]: e.get("episodeFileId") for e in episodes}
            == {
                eid: e.get("episodeFileId")
                for eid, e in self.episodes.items()
                if e["seriesId"] == ident
            }
        )
        return row, episodes
