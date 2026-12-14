"""Plan library changes from complete filesystem, Arr and playback evidence."""

from collections import Counter, defaultdict
from pathlib import Path
import re

from library_arr import MOVIE, TV, normalized, episode_numbers
from library_database import TABLES


def same_movie(item, title):
    """Require a title and year in the file itself. Unknown cuts are never discarded."""
    stem = Path(item.path).stem
    if re.search(r"(?i)\b(?:part|pt|disc|disk|cd)[ ._-]*\d", stem):
        return False
    match = re.match(r"(.+?)[ ._-]+[\[(]?((?:19|20)\d{2})(?!\d)", stem)
    if (
        not match
        or normalized(match[1]) != normalized(title["title"])
        or int(match[2]) != title["year"]
    ):
        return False
    # An unlabeled second cut is ambiguous. Only recognize conventional release tags.
    tail = re.sub(r"^[\]) ._-]+", "", stem[match.end() :])
    return bool(
        item.edition
        or not tail
        or re.match(
            r"(?i)^\[?(?:2160p|1080[pi]|720p|576p|480p|web[- .]?dl|webrip|bluray|blu-ray|hdtv|dvd|x26[45]|hevc|remux)\b",
            tail,
        )
        and not re.search(
            r"(?i)edition|\bcut\b|extended|unrated|imax|alternate|remaster", tail
        )
    )


def plan(items, index, results):
    """Return path -> (reason, protected keeper paths). Never remove partial coverage."""
    by_id = defaultdict(list)
    for path, ident in index.managed.items():
        if path in items and results.get(path) == "passed":
            by_id[ident].append(path)
    actions = {}
    for path, f in items.items():
        ident = index.owner(path)
        if f.category == "subtitle":
            continue
        if not ident or not f.stable or ident in index.busy:
            actions[path] = ("review", [])
            continue
        if path in index.managed:
            if results.get(path) == "damaged":
                if index.kind == TV and not index.coverage[path]:
                    actions[path] = ("review", [])
                else:
                    actions[path] = ("damaged", [])
            elif results.get(path) != "passed":
                actions[path] = ("review", [])
            continue
        keep = by_id[ident]
        actions[path] = ("review", [])
        if not keep:
            continue
        if f.category in ("sidecar", "extra"):
            # Do not infer a second feature is an extra just because of its container.
            if (
                index.kind == TV
                and f.category == "extra"
                and episode_numbers(Path(path).stem)
            ):
                continue
            if not f.edition:
                actions[path] = (f.category, keep[:1])
        elif f.category == "video" and index.kind == MOVIE:
            if len(keep) != 1:
                continue
            if f.edition != items[keep[0]].edition:
                if f.edition:
                    actions.pop(path)
                continue
            if same_movie(f, index.titles[ident]):
                actions[path] = ("duplicate", keep)
        elif f.category == "video":
            needed = index.links(path)
            if not needed:
                continue
            matches = [p for p in keep if index.coverage[p] & needed]
            if matches and needed.issubset(
                set().union(*(index.coverage[p] for p in matches))
            ):
                actions[path] = ("duplicate", matches)
    return actions


def inventory(index, items, checks, actions, tables, summary):
    """Normalize current per-title, per-edition and per-episode associations for SQL."""
    kind = index.kind
    linked = set()
    counts = Counter()
    absent = Counter()
    paths = set(items)
    present = {index.managed[p] for p in paths if p in index.managed}
    for path, item in items.items():
        reason = actions.get(path, (None,))[0]
        result, stamp = checks.get(path, (None, None))
        tables["media_files"].append(
            (
                kind,
                path,
                item.size,
                item.token,
                path in index.managed,
                result,
                stamp,
                reason,
            )
        )
        if item.category == "subtitle":
            tables["subtitles"].append((kind, path))
        if item.category not in ("video", "extra") and path not in index.managed:
            continue
        summary["videos"] += 1
        summary["bytes"] += item.size
        if (
            kind == MOVIE
            and index.owner(path)
            and (item.category == "video" or path in index.managed)
        ):
            tables["movie_editions"].append(
                (path, index.owner(path), item.edition or None)
            )
        if kind == TV:
            for eid in index.links(path):
                tables["file_episodes"].append((path, eid))
                if path in index.managed:
                    linked.add(eid)
    for folder, ident in index.folders.items():
        title = index.titles[ident]
        row = (
            ident,
            title["title"],
            title.get("year"),
            title[index.api.external],
            title.get("imdbId"),
            title.get("monitored"),
            folder,
        )
        if kind == MOVIE:
            tables["movies"].append((*row, ident not in present))
            summary["missing_movies"] += int(ident not in present)
        else:
            tables["tv_series"].append(row)
    for eid, ep in index.episodes.items():
        key = ep["seriesId"], ep["seasonNumber"]
        counts[key] += 1
        missing = eid not in linked
        absent[key] += int(missing)
        tables["tv_episodes"].append(
            (
                eid,
                *key,
                ep["episodeNumber"],
                ep.get("title"),
                ep.get("airDate"),
                ep.get("monitored"),
                missing,
            )
        )
    tables["tv_seasons"].extend((*k, v, absent[k]) for k, v in counts.items())
    summary["missing_episodes"] += sum(absent.values())
    summary["missing_seasons"] += sum(v == absent[k] for k, v in counts.items())
    summary["registrations"] += len(index.registrations)


def duplicate_seasons(index, actions):
    """Count full duplicate seasons only when each Sonarr episode has redundant coverage."""
    if index.kind != TV:
        return 0
    expected = defaultdict(set)
    redundant = defaultdict(set)
    for eid, ep in index.episodes.items():
        expected[(ep["seriesId"], ep["seasonNumber"])].add(eid)
    for path, (reason, _) in actions.items():
        if reason == "duplicate":
            for eid in index.links(path):
                ep = index.episodes[eid]
                redundant[(ep["seriesId"], ep["seasonNumber"])].add(eid)
    return sum(covered == expected[key] for key, covered in redundant.items())


def snapshot(groups, summary):
    """Build a single cross-library snapshot after both inventories succeeded."""
    tables = {name: [] for name in TABLES}
    for index, items, checks, actions in groups:
        inventory(index, items, checks, actions, tables, summary)
    for field in (
        "movies",
        "tv_series",
        "tv_seasons",
        "tv_episodes",
        "media_files",
        "subtitles",
    ):
        summary[field] = len(tables[field])
    return tables
