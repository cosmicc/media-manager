"""Private repair receipts and exact, monitored replacement commands."""

import os
from pathlib import Path
import time

from library_arr import MOVIE, positive
from library_files import File, WEEK, clean, directory, playback, require, signature


def targets(index, path):
    """Persist immutable external identity and every affected episode before moving."""
    ident = index.managed[path]
    return dict(
        repair="rescan",
        title_id=ident,
        external=index.titles[ident][index.api.external],
        folder=Path(path).parts[0],
        file_id=index.files[path],
        episodes=sorted(index.coverage[path]),
    )


def repair(api, row, root, user, guards, save):
    """Advance one step. Persist send intent first so a lost reply cannot duplicate searches."""
    stage = row["repair"]
    if stage in ("verified", "uncertain", "failed"):
        return
    ident = positive(row["title_id"])
    movie = api.kind == MOVIE
    title = api.request(api.route + "/" + str(ident))
    require(
        title["id"] == ident
        and title[api.external] == row["external"]
        and api.relative(title["path"]) == row["folder"]
    )
    if ident in api.queued():
        return

    def advance(state, **fields):
        row.update(repair=state, **fields)
        save(row)

    if stage == "rescan":
        advance("uncertain")
        advance("rescanning", command=api.rescan(ident))
        return
    if stage in ("rescanning", "searching"):
        result = api.request("command/" + str(positive(row["command"])))
        require(result["id"] == row["command"])
        if result["status"] in ("queued", "started"):
            return
        if result["status"] != "completed":
            advance("failed")
            return
        advance("waiting" if stage == "searching" else "inspected")
    files, episodes = api.details(title)
    mapping = {positive(f["id"]): f for f in files}
    wanted = []
    if not movie:
        by_id = {e["id"]: e for e in episodes if e["seriesId"] == ident}
        wanted = [by_id[positive(e)] for e in row["episodes"]]
        require(bool(wanted))
    file_ids = set(mapping) if movie else {e.get("episodeFileId") for e in wanted}
    if file_ids and all(file_ids):
        replacements = []
        for file_id in file_ids:
            media = mapping[file_id]
            relative = (
                api.relative(media["path"])
                if media.get("path")
                else row["folder"] + "/" + media["relativePath"]
            )
            require(relative.startswith(row["folder"] + "/"))
            if file_id == row["file_id"]:
                return
            try:
                path = clean(relative)
                with directory(root / path.parent) as parent:
                    item = File(
                        api.kind,
                        relative,
                        signature(
                            os.stat(path.name, dir_fd=parent, follow_symlinks=False)
                        ),
                    )
            except FileNotFoundError:
                return
            if playback(root, item, user, guards) != "passed":
                return
            replacements.append(relative)
        advance("verified", verified=int(time.time()), keepers=replacements)
        return
    if title.get("monitored") is not True:
        if row["repair"] != "unmonitored":
            advance("unmonitored")
        return
    missing = [
        e["id"]
        for e in wanted
        if e.get("monitored") is True and not e.get("episodeFileId")
    ]
    if not movie and not missing:
        if row["repair"] != "unmonitored":
            advance("unmonitored")
        return
    if time.time() - row.get("searched", 0) < WEEK:
        return
    if row.get("attempts", 0) >= 3:
        advance("failed")
        return
    advance("uncertain", searched=int(time.time()), attempts=row.get("attempts", 0) + 1)
    command = (
        api.command("MoviesSearch", movieIds=[ident])
        if movie
        else api.command("EpisodeSearch", episodeIds=missing)
    )
    advance("searching", command=command)
