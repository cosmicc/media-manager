"""Central library catalog. Only the OMV installer may provision or migrate it."""

from contextlib import contextmanager
import json
import re

DATABASE = "media_manager"
VERSION = 1
READER = "media_manager_reader"

# The public catalog contains relative paths only. Operational tables are deliberately
# separate from the stable views granted to external applications.
SCHEMA = """
CREATE SCHEMA library;
REVOKE ALL ON SCHEMA public FROM PUBLIC;
CREATE TABLE library.version (revision integer PRIMARY KEY);
INSERT INTO library.version VALUES (1);
CREATE TABLE library.movies (
    id bigint PRIMARY KEY, title text NOT NULL, year integer, tmdb_id bigint,
    imdb_id text, monitored boolean, folder text, missing boolean);
CREATE TABLE library.tv_series (
    id bigint PRIMARY KEY, title text NOT NULL, year integer, tvdb_id bigint,
    imdb_id text, monitored boolean, folder text);
CREATE TABLE library.tv_seasons (
    series_id bigint REFERENCES library.tv_series, season integer,
    expected integer, missing integer, PRIMARY KEY(series_id,season));
CREATE TABLE library.tv_episodes (
    id bigint PRIMARY KEY, series_id bigint REFERENCES library.tv_series,
    season integer, episode integer, title text, air_date text,
    monitored boolean, missing boolean);
CREATE TABLE library.media_files (
    kind text, path text, size_bytes bigint, identity text, managed boolean,
    playback text, checked_at bigint, finding text, PRIMARY KEY(kind,path));
CREATE TABLE library.movie_editions (
    path text PRIMARY KEY, movie_id bigint REFERENCES library.movies, edition text);
CREATE TABLE library.file_episodes (
    path text, episode_id bigint REFERENCES library.tv_episodes,
    PRIMARY KEY(path,episode_id));
CREATE TABLE library.subtitles (kind text, path text, PRIMARY KEY(kind,path));
CREATE TABLE library.playback_cache (
    kind text, path text, identity text, result text, checked_at bigint,
    PRIMARY KEY(kind,path));
CREATE TABLE library.scan_history (
    scan_id text PRIMARY KEY, completed_at timestamptz DEFAULT now(), summary jsonb);
CREATE TABLE library.cleanup_history (
    receipt text PRIMARY KEY, kind text, path text, reason text, size_bytes bigint,
    moved_at timestamptz DEFAULT now(), purged_at timestamptz);
CREATE TABLE library.repair_queue (
    receipt text PRIMARY KEY, state text, details jsonb, updated_at timestamptz DEFAULT now());
CREATE TABLE library.repair_history (
    receipt text, state text, occurred_at timestamptz DEFAULT now(), details jsonb);
CREATE TABLE library.first_seen (
    kind text, path text, discovered_at timestamptz DEFAULT now(), PRIMARY KEY(kind,path));
CREATE VIEW library.library_movies AS
    SELECT m.*,e.edition,e.path,f.size_bytes,f.managed,f.playback,f.checked_at
    FROM library.movies m LEFT JOIN library.movie_editions e ON m.id=e.movie_id
    LEFT JOIN library.media_files f ON f.kind='movies' AND f.path=e.path;
CREATE VIEW library.library_tv_shows AS SELECT * FROM library.tv_series;
CREATE VIEW library.library_episodes AS
    SELECT t.*,s.title AS series_title,s.tvdb_id,e.path,f.size_bytes,f.managed,f.playback,f.checked_at
    FROM library.tv_episodes t JOIN library.tv_series s ON t.series_id=s.id
    LEFT JOIN library.file_episodes e ON e.episode_id=t.id
    LEFT JOIN library.media_files f ON f.kind='tv_shows' AND f.path=e.path;
CREATE VIEW library.library_missing_media AS
    SELECT 'movies' AS kind,id,title,NULL::int AS season,NULL::int AS episode FROM library.movies WHERE missing
    UNION ALL SELECT 'tv_shows',t.id,s.title,t.season,t.episode FROM library.tv_episodes t
    JOIN library.tv_series s ON s.id=t.series_id WHERE t.missing;
CREATE VIEW library.library_statistics AS
    SELECT kind,count(*) AS files,sum(size_bytes) AS size_bytes FROM library.media_files GROUP BY kind;
CREATE VIEW library.library_recently_added AS
    SELECT f.kind,f.path,f.size_bytes,a.discovered_at FROM library.media_files f
    JOIN library.first_seen a USING(kind,path) ORDER BY a.discovered_at DESC;
"""

TABLES = (
    "movies",
    "tv_series",
    "tv_seasons",
    "tv_episodes",
    "media_files",
    "movie_editions",
    "file_episodes",
    "subtitles",
)


def connect(settings: dict, admin=None, database=DATABASE):
    """Load the distro driver only on enrolled OMV systems. Never accept a DSN."""
    import psycopg

    user, password = admin or (settings["user"], settings["password"])
    return psycopg.connect(
        host=settings["host"],
        port=settings["port"],
        dbname=database,
        user=user,
        password=password,
        sslmode="verify-full",
        sslrootcert=settings["ca"],
        gssencmode="disable",
        connect_timeout=8,
        autocommit=True,
        options="-c search_path=pg_catalog -c statement_timeout=120000 -c lock_timeout=5000",
    )


def provision(settings: dict, admin: tuple[str, str]) -> None:
    """Bootstrap a dedicated database. Never reset credentials or adopt foreign roles."""
    from psycopg import sql

    user = settings["user"]
    if not re.fullmatch(r"media_manager_app_[a-f0-9]{16}", user):
        raise ValueError("Invalid application role")
    app = sql.Identifier(user)
    marker = "media-manager v5 " + user
    with connect(settings, admin, "postgres") as server:
        server.execute("SELECT pg_advisory_lock(528193741)")
        info = server.execute(
            "SELECT pg_get_userbyid(datdba) FROM pg_database WHERE datname=%s",
            (DATABASE,),
        ).fetchone()
        if info is None:
            server.execute("CREATE DATABASE media_manager")
        with connect(settings, admin) as db:
            if not db.execute("SELECT to_regnamespace('library')").fetchone()[0]:
                if db.execute(
                    """SELECT 1 FROM pg_namespace WHERE nspname NOT LIKE 'pg_%'
                                AND nspname NOT IN ('public','information_schema')
                                UNION ALL SELECT 1 FROM pg_class WHERE relnamespace='public'::regnamespace"""
                ).fetchone():
                    raise ValueError("Existing database contains unrelated objects")
                with db.transaction():
                    db.execute("REVOKE ALL ON DATABASE media_manager FROM PUBLIC")
                    # Both role creations and the schema commit together. Existing
                    # names cause a rollback instead of reassigning another app's role.
                    encrypted = db.pgconn.encrypt_password(
                        settings["password"].encode(), user.encode(), b"scram-sha-256"
                    )
                    db.execute(
                        sql.SQL("CREATE ROLE {} LOGIN PASSWORD {}").format(
                            app, sql.Literal(encrypted.decode())
                        )
                    )
                    db.execute("CREATE ROLE media_manager_reader NOLOGIN")
                    db.execute(SCHEMA)
                    db.execute(
                        sql.SQL("COMMENT ON SCHEMA library IS {}").format(
                            sql.Literal(marker)
                        )
                    )
                    for grant in (
                        "GRANT CONNECT ON DATABASE media_manager TO {}, media_manager_reader",
                        "GRANT USAGE ON SCHEMA library TO {}, media_manager_reader",
                        "GRANT SELECT, INSERT, UPDATE, DELETE ON ALL TABLES IN SCHEMA library TO {}",
                        "REVOKE INSERT, UPDATE, DELETE ON library.version FROM {}",
                    ):
                        db.execute(sql.SQL(grant).format(app))
                    db.execute(
                        """GRANT SELECT ON library.library_movies,library.library_tv_shows,
                               library.library_episodes,library.library_missing_media,
                               library.library_statistics,library.library_recently_added TO media_manager_reader"""
                    )
            elif db.execute(
                "SELECT obj_description('library'::regnamespace,'pg_namespace')"
            ).fetchone() != (marker,):
                raise ValueError("Unrecognized library database")
    with catalog(settings):
        pass


@contextmanager
def catalog(settings: dict):
    """Refuse an unrecognized schema, privileged login or concurrent catalog writer."""
    with connect(settings) as db:
        if (
            db.execute(
                """SELECT v.revision, obj_description('library'::regnamespace,'pg_namespace')
                          FROM library.version v, pg_roles r WHERE rolname=current_user
                          AND NOT (rolsuper OR rolcreatedb OR rolcreaterole OR rolreplication OR rolbypassrls)"""
            ).fetchall()
            != [(VERSION, "media-manager v5 " + settings["user"])]
        ):
            raise ValueError("Unsupported library schema or role")
        if not db.execute("SELECT pg_try_advisory_lock(528193742)").fetchone()[0]:
            raise RuntimeError("Another library worker is connected")
        yield Catalog(db)


class Catalog:
    """Publish consistent inventory snapshots and durable operational events."""

    def __init__(self, db):
        self.db = db

    def ping(self):
        """Check the writer session before any external change."""
        self.db.execute("SELECT 1")

    def cache(self):
        """Load playback checkpoints without treating a cached result as deletion authority."""
        return {
            (k, p): (identity, result, stamp)
            for k, p, identity, result, stamp in self.db.execute(
                "SELECT * FROM library.playback_cache"
            )
        }

    def checkpoint(self, rows):
        """Persist completed decoder work so maintenance can interrupt a large scan."""
        if rows:
            with self.db.transaction(), self.db.cursor() as cursor:
                cursor.executemany(
                    """INSERT INTO library.playback_cache VALUES (%s,%s,%s,%s,%s)
                    ON CONFLICT(kind,path) DO UPDATE SET identity=excluded.identity,
                    result=excluded.result,checked_at=excluded.checked_at""",
                    rows,
                )

    def publish(self, tables: dict, scan_id: str, summary: dict):
        """Replace only current inventory in a single MVCC transaction, retaining history."""
        with self.db.transaction(), self.db.cursor() as cur:
            for name in reversed(TABLES):
                cur.execute("DELETE FROM library." + name)
            for name in TABLES:
                with cur.copy("COPY library." + name + " FROM STDIN") as stream:
                    for row in tables[name]:
                        stream.write_row(row)
            cur.execute(
                """INSERT INTO library.first_seen(kind,path)
                        SELECT kind,path FROM library.media_files ON CONFLICT DO NOTHING"""
            )
            cur.execute(
                """DELETE FROM library.playback_cache c WHERE NOT EXISTS
                        (SELECT 1 FROM library.media_files f WHERE f.kind=c.kind AND f.path=c.path)"""
            )
            cur.execute(
                "INSERT INTO library.scan_history(scan_id,summary) VALUES (%s,%s)",
                (scan_id, json.dumps(summary)),
            )

    def record(self, row: dict):
        """Mirror a private, locally authorized receipt. Replays are idempotent."""
        with self.db.transaction():
            self.db.execute(
                """INSERT INTO library.cleanup_history
                (receipt,kind,path,reason,size_bytes,moved_at,purged_at)
                VALUES (%s,%s,%s,%s,%s,to_timestamp(%s),to_timestamp(%s))
                ON CONFLICT(receipt) DO UPDATE SET purged_at=excluded.purged_at""",
                (
                    row["id"],
                    row["kind"],
                    row["path"],
                    row["reason"],
                    row["size"],
                    row["time"],
                    row.get("purged"),
                ),
            )
            if "repair" in row:
                args = (row["id"], row["repair"], json.dumps(row))
                changed = self.db.execute(
                    """INSERT INTO library.repair_queue(receipt,state,details)
                    VALUES (%s,%s,%s) ON CONFLICT(receipt) DO UPDATE SET state=excluded.state,
                    details=excluded.details,updated_at=now() WHERE library.repair_queue.details<>excluded.details""",
                    args,
                )
                if changed.rowcount:
                    self.db.execute(
                        "INSERT INTO library.repair_history(receipt,state,details) VALUES (%s,%s,%s)",
                        args,
                    )
