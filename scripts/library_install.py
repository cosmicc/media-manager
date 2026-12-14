"""Interactive OMV enrollment, dependency installation and database bootstrap."""

import getpass
import importlib
import importlib.util
import json
import os
from pathlib import Path
import pwd
import re
import secrets

from library_arr import Arr, positive
from library_database import catalog, provision
from library_files import KINDS, directory, require
from library_service import CONFIG, CONTROL, CRON, LEGACY_SCHEDULE, SCHEDULE, STATE, verify_sources
from maintenance import atomic_json, root_config
from media_backup import source_identity, identity, mount_info, no_nested_mounts
from scripts.install_prompts import ask_with_help
from scripts.maintenance_install import InstallError
from snapraid_guarded import load_settings, private_file


def choose(installer, label, values):
    """Require an explicit numbered choice. Remote labels are terminal-escaped."""
    require(values, "No available " + label)
    for number, value in enumerate(values, 1):
        installer.output(f"{number}. {ascii(value)}")
    while True:
        answer = installer.question("LIBRARY_CHOICE", label + " number: ").strip()
        if answer.isdecimal() and 1 <= int(answer) <= len(values):
            return int(answer) - 1
        installer.output("Select one of the listed numbers.")


def secret(installer, prompt):
    """Never echo an Arr or administrator credential."""
    return ask_with_help(
        "LIBRARY_SECRET", prompt, read=getpass.getpass, output=installer.output
    )


def application(installer, kind):
    """Ask for a reachable API origin, then discover roots and quality profiles."""
    label = "Radarr" if kind == "movies" else "Sonarr"
    settings = {
        "url": installer.question(
            "LIBRARY_URL", label + " base URL from OMV: "
        ).strip(),
        "key": secret(installer, label + " API key: ").strip(),
    }
    api = Arr(kind, settings)
    roots = [
        r["path"]
        for r in api.request("rootfolder")
        if r.get("accessible", True) is True
    ]
    root = roots[choose(installer, label + " root matching " + kind, roots)]
    require(Path(root).is_absolute() and ".." not in Path(root).parts and root != "/")
    profiles = api.request("qualityprofile")
    index = choose(
        installer,
        label + " quality profile for new titles",
        [p["name"] for p in profiles],
    )
    settings.update(root=root, profile=positive(profiles[index]["id"]))
    return settings


def sources(installer):
    """Bind both exact video directories to the registered production storage."""
    backup = root_config(installer.paths.config).get("media_backup", {})
    paths = {}
    for kind in KINDS:
        default = backup.get("sources", {}).get(kind, "")
        supplied = (
            installer.question(
                "LIBRARY_ROOT", f"OMV {kind} directory [{default}]: "
            ).strip()
            or default
        )
        path = Path(supplied)
        require(
            path.name == kind
            and path.is_absolute()
            and path.resolve(strict=True) == path,
            "Use an absolute, unlinked directory ending in " + kind,
        )
        with directory(path):
            no_nested_mounts(path)
        paths[kind] = str(path)
    require(
        Path(paths["movies"]).parent == Path(paths["tv_shows"]).parent,
        "Both directories must share the same video parent",
    )
    mounts = {kind: source_identity(path) for kind, path in paths.items()}
    pool = mounts["movies"]["mount"]["target"]
    require(
        all(r["mount"]["target"] == pool for r in mounts.values())
        and Path(paths["movies"]).parent.stat().st_dev
        == Path(paths["movies"]).stat().st_dev,
        "Quarantine requires a same-mount video parent",
    )
    data = load_settings()["layout"]["data"]
    physical = {m["target"]: identity(m) for m in (mount_info(d["path"]) for d in data)}
    if "mergerfs" in mounts["movies"]["mount"]["fstype"]:
        active = {
            str(Path(p).resolve(strict=True))
            for p in os.getxattr(Path(pool) / ".mergerfs", "user.mergerfs.srcmounts")
            .decode()
            .rstrip("\0")
            .split(":")
            if p
        }
        require(
            bool(active) and active.issubset(physical), "Unregistered mergerfs branches"
        )
        physical = {k: physical[k] for k in active}
    else:
        require(pool in physical, "Source must be on the enrolled array")
    config = dict(
        sources=paths,
        source_mounts=mounts,
        required_mounts=physical,
        mergerfs_pool=pool,
    )
    verify_sources(config)
    return config


def database_settings(installer):
    """Accept individual TLS parameters. Persist only a generated application password."""
    host = installer.question("LIBRARY_DB", "Central PostgreSQL host: ").strip()
    port = int(
        installer.question("LIBRARY_DB", "PostgreSQL port [5432]: ").strip() or 5432
    )
    ca = (
        installer.question(
            "LIBRARY_CA",
            "Trusted CA certificate path [/etc/ssl/certs/ca-certificates.crt]: ",
        ).strip()
        or "/etc/ssl/certs/ca-certificates.crt"
    )
    require(
        re.fullmatch(r"[a-zA-Z0-9][a-zA-Z0-9.:-]*", host)
        and 1 <= port <= 65535
        and Path(ca).is_absolute(),
        "Invalid database connection settings",
    )
    installer.info(Path(ca))
    return dict(
        host=host,
        port=port,
        ca=ca,
        user="media_manager_app_" + secrets.token_hex(8),
        password=secrets.token_urlsafe(36),
    )


def dependencies(installer):
    """Use Debian packages, never a privileged pip installation."""
    packages = []
    if importlib.util.find_spec("psycopg") is None:
        packages.append("python3-psycopg")
    if not all(Path("/usr/bin", p).is_file() for p in ("ffprobe", "ffmpeg")):
        packages.append("ffmpeg")
    if not Path("/etc/ssl/certs/ca-certificates.crt").is_file():
        packages.append("ca-certificates")
    if packages:
        installer.required(("apt-get",))
        installer.run(["apt-get", "update"], timeout=600)
        installer.run(
            ["apt-get", "install", "--yes", "--no-install-recommends", *packages],
            timeout=900,
        )
        importlib.invalidate_caches()
    installer.required(("ffmpeg", "ffprobe", "/usr/bin/sleep"))
    importlib.import_module("psycopg")


def setup(installer, enable=False):
    """Run only under idle_setup. Never implicitly approve a preview on upgrade."""
    if not installer.existing(CONFIG):
        require(
            not enable,
            "Enroll the library and review the first inventory before enabling",
        )
        if installer.question(
            "LIBRARY_ENABLE", "Configure weekly library management on OMV? [y/N] "
        ).strip().lower() not in ("y", "yes"):
            return
    dependencies(installer)
    installer.directory(STATE, private=True)
    if not installer.existing(CONFIG):
        config = sources(installer)
        user = (
            installer.question(
                "LIBRARY_USER",
                "Unprivileged OMV account for playback checks [nobody]: ",
            ).strip()
            or "nobody"
        )
        account = pwd.getpwnam(user)
        require(
            account.pw_uid > 0 and account.pw_gid > 0,
            "Choose a non-root decoder account",
        )
        config.update(
            decoder_user=user,
            apps={k: application(installer, k) for k in KINDS},
            database=database_settings(installer),
            provisioned=False,
        )
        # Save the randomly generated runtime login before the first CREATE DATABASE.
        installer.json_file(CONFIG, config)
    config = json.loads(private_file(CONFIG, private=True))
    verify_sources(config)
    for kind in KINDS:
        Arr(kind, config["apps"][kind]).available()
    db = config["database"]
    if not config["provisioned"]:
        admin = installer.question(
            "LIBRARY_ADMIN", "One-time PostgreSQL provisioning username: "
        ).strip()
        installer.output(
            "Provisioning database media_manager with restricted login "
            + db["user"]
            + "."
        )
        provision(
            db,
            (admin, secret(installer, "One-time PostgreSQL provisioning password: ")),
        )
        config["provisioned"] = True
        atomic_json(CONFIG, config, 0o600)
    with catalog(db):
        pass
    if not installer.existing(CONTROL):
        installer.json_file(CONTROL, {"enabled": False, "reviewed": False})
    control = json.loads(private_file(CONTROL, private=True))
    if enable and not control["enabled"]:
        require(
            control.get("reviewed") is True
            and control.get("summary", {}).get("mode") == "preview"
            and (STATE / "preview.json").is_file(),
            "No successful preview to approve",
        )
        installer.output(json.dumps(control["summary"], indent=2))
        require(
            installer.question(
                "LIBRARY_APPROVE", "Type ENABLE to authorize automatic changes: "
            )
            == "ENABLE",
            "Library remains in preview mode",
        )
        from library_service import slot, clock

        control.update(enabled=True, slot=slot(clock()))
        atomic_json(CONTROL, control, 0o600)
    installer.schedule(CRON, SCHEDULE, previous=LEGACY_SCHEDULE)
    installer.output(
        "Library automatic processing enabled."
        if control["enabled"]
        else "Inventory only. Review with sudo media-maintenance library-review, then sudo ./install.sh --enable-library."
    )


def install_library(installer, enable=False):
    """Sanitize exceptions from DB and HTTP drivers before they reach installer output."""
    try:
        setup(installer, enable)
    except (InstallError, EOFError):
        raise
    except Exception as error:
        if type(error).__module__.startswith("psycopg"):
            detail = (
                "PostgreSQL "
                + str(getattr(error, "sqlstate", None) or "connection failed")
                + "; check TLS, pg_hba, server permissions and dedicated database/role names"
            )
        elif type(error) is ValueError:
            detail = "check library paths, profile choices, enrollment and approval"
        else:
            detail = "check dependencies, OMV account, storage and Arr connectivity"
        raise InstallError(
            "Library setup stopped (" + type(error).__name__ + "): " + detail
        ) from None
