"""Exercise the installer against a throwaway, loopback-only TLS PostgreSQL cluster."""

import importlib.util
import os
from pathlib import Path
import secrets
import shutil
import socket
import subprocess
import tempfile
import unittest

from library_database import TABLES, catalog, connect, provision


@unittest.skipUnless(
    os.geteuid()
    and importlib.util.find_spec("psycopg")
    and all(shutil.which(cmd) for cmd in ("initdb", "pg_ctl", "openssl")),
    "requires unprivileged local PostgreSQL binaries, psycopg and openssl",
)
class DatabaseTests(unittest.TestCase):
    """Never consume production credentials or connect to a configured host."""

    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        root = Path(tmp.name)

        def run(*cmd):
            subprocess.run(
                cmd,
                cwd=root,
                check=True,
                stdout=subprocess.DEVNULL,
                stderr=subprocess.PIPE,
                timeout=45,
            )

        with socket.socket() as pick:
            pick.bind(("127.0.0.1", 0))
            port = pick.getsockname()[1]
        run(
            "openssl",
            "req",
            "-new",
            "-newkey",
            "rsa:2048",
            "-nodes",
            "-x509",
            "-days",
            "1",
            "-subj",
            "/CN=127.0.0.1",
            "-addext",
            "subjectAltName=IP:127.0.0.1",
            "-out",
            "server.crt",
            "-keyout",
            "server.key",
        )
        (root / "server.key").chmod(0o600)
        self.admin = ("bootstrap", secrets.token_hex(24))
        (root / "password").write_text(self.admin[1])
        run(
            "initdb",
            "-D",
            "db",
            "--auth=scram-sha-256",
            "-U",
            "bootstrap",
            "--pwfile=password",
            "--locale=C",
            "-E",
            "UTF8",
        )
        (root / "db" / "postgresql.auto.conf").write_text(
            "ssl=on\nssl_cert_file='../server.crt'\nssl_key_file='../server.key'\n"
            f"port={port}\nlisten_addresses='127.0.0.1'\nunix_socket_directories=''\n"
        )
        run("pg_ctl", "-D", "db", "-l", "server.log", "start")
        self.addCleanup(run, "pg_ctl", "-D", "db", "-m", "fast", "stop")
        self.settings = dict(
            host="127.0.0.1",
            port=port,
            ca=str(root / "server.crt"),
            user="media_manager_app_" + secrets.token_hex(8),
            password=secrets.token_hex(24),
        )

    def test_bootstrap_rerun_runtime_catalog_and_reader(self):
        import psycopg
        from psycopg import sql

        settings = self.settings
        # Exercise the documented non-superuser provisioning account.
        installer = ("installer", secrets.token_hex(24))
        with connect(settings, self.admin, "postgres") as server:
            server.execute(
                sql.SQL(
                    "CREATE ROLE installer LOGIN CREATEROLE CREATEDB PASSWORD {}"
                ).format(sql.Literal(installer[1]))
            )
        provision(settings, installer)
        provision(settings, installer)
        with catalog(settings) as app:
            self.assertTrue(
                app.db.execute(
                    "SELECT ssl FROM pg_stat_ssl WHERE pid=pg_backend_pid()"
                ).fetchone()[0]
            )
            with self.assertRaises(psycopg.errors.InsufficientPrivilege):
                app.db.execute("CREATE TABLE library.forbidden(id int)")
            with self.assertRaises(RuntimeError), catalog(settings):
                self.fail("Concurrent writer admitted")
            tables = {k: [] for k in TABLES}
            tables["movies"] = [(7, "Film", 2022, 228, "tt000", True, "Film", False)]
            tables["movie_editions"] = [("Film/test.mkv", 7, None)]
            tables["media_files"] = [
                ("movies", "Film/test.mkv", 42, "version", True, "passed", 999, None)
            ]
            app.checkpoint([("movies", "Film/test.mkv", "version", "passed", 999)])
            app.publish(tables, "first", {"movies": 1})
            self.assertEqual(
                app.cache()["movies", "Film/test.mkv"], ("version", "passed", 999)
            )
            tables["movies"] *= 2
            with self.assertRaises(psycopg.errors.UniqueViolation):
                app.publish(tables, "bad", {})
            row = dict(
                id="id",
                kind="movies",
                path="Film/test.mkv",
                reason="damaged",
                size=42,
                time=5,
                repair="rescan",
            )
            app.record(row)
            app.record(row)
            self.assertEqual(
                app.db.execute(
                    "SELECT count(*) FROM library.repair_history"
                ).fetchone(),
                (1,),
            )
        with connect(settings, self.admin) as db:
            db.execute("SET ROLE media_manager_reader")
            self.assertEqual(
                db.execute("SELECT title,path FROM library.library_movies").fetchall(),
                [("Film", "Film/test.mkv")],
            )
            for table in ("movies", "repair_queue", "scan_history"):
                with self.assertRaises(psycopg.errors.InsufficientPrivilege):
                    db.execute("SELECT * FROM library." + table)
        with self.assertRaises(ValueError):
            provision(
                dict(settings, user="media_manager_app_" + secrets.token_hex(8)),
                installer,
            )
        with self.assertRaises(psycopg.OperationalError):
            connect(
                dict(settings, ca=str(Path(settings["ca"]).with_name("absent.pem")))
            )

    def test_unrelated_database_preserved(self):
        with connect(self.settings, self.admin, "postgres") as server:
            server.execute("CREATE DATABASE media_manager")
        with connect(self.settings, self.admin) as db:
            db.execute("CREATE TABLE public.unrelated(id int)")
            with self.assertRaises(ValueError):
                provision(self.settings, self.admin)
            self.assertEqual(
                db.execute("SELECT count(*) FROM public.unrelated").fetchone(), (0,)
            )
