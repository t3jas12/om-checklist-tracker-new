import os
import subprocess
import sys
from collections import defaultdict, deque
from urllib.parse import urlparse

import psycopg
from django.conf import settings
from django.core.management.base import BaseCommand, CommandError
from psycopg import sql


def _normalize_pg_url(url: str) -> str:
    raw = (url or "").strip().strip('"').strip("'")
    if not raw or "://" not in raw or "@" not in raw:
        return raw
    scheme, rest = raw.split("://", 1)
    userinfo, hostpart = rest.rsplit("@", 1)
    if ":" in userinfo:
        user, pwd = userinfo.split(":", 1)
        if "#" in pwd:
            pwd = pwd.replace("#", "%23")
        return f"{scheme}://{user}:{pwd}@{hostpart}"
    return raw


def _mask_url(url: str) -> str:
    p = urlparse(url)
    return f"{p.scheme}://***@{p.hostname}:{p.port}{p.path}"


def _list_public_tables(conn):
    with conn.cursor() as cur:
        cur.execute(
            """
            SELECT tablename
            FROM pg_tables
            WHERE schemaname = 'public'
            ORDER BY tablename
            """
        )
        return [r[0] for r in cur.fetchall()]


def _topo_sort_tables(conn, tables):
    table_set = set(tables)
    children = defaultdict(set)
    indegree = {t: 0 for t in tables}
    with conn.cursor() as cur:
        cur.execute(
            """
            SELECT conrelid::regclass::text AS child_tbl,
                   confrelid::regclass::text AS parent_tbl
            FROM pg_constraint
            WHERE contype = 'f'
              AND connamespace = 'public'::regnamespace
            """
        )
        for child_raw, parent_raw in cur.fetchall():
            child = child_raw.replace("public.", "").strip('"')
            parent = parent_raw.replace("public.", "").strip('"')
            if child in table_set and parent in table_set and child != parent:
                if child not in children[parent]:
                    children[parent].add(child)
                    indegree[child] += 1

    q = deque(sorted(t for t, deg in indegree.items() if deg == 0))
    ordered = []
    while q:
        cur_t = q.popleft()
        ordered.append(cur_t)
        for ch in sorted(children[cur_t]):
            indegree[ch] -= 1
            if indegree[ch] == 0:
                q.append(ch)
    for t in tables:
        if t not in ordered:
            ordered.append(t)
    return ordered


def _get_table_columns(conn, table):
    with conn.cursor() as cur:
        cur.execute(
            """
            SELECT column_name
            FROM information_schema.columns
            WHERE table_schema = 'public' AND table_name = %s
            ORDER BY ordinal_position
            """,
            (table,),
        )
        return [r[0] for r in cur.fetchall()]


def _count_rows(conn, tables):
    counts = {}
    with conn.cursor() as cur:
        for t in tables:
            cur.execute(sql.SQL("SELECT COUNT(*) FROM public.{}").format(sql.Identifier(t)))
            counts[t] = cur.fetchone()[0]
    return counts


class Command(BaseCommand):
    help = "Replicate schema and data from the primary PostgreSQL DB (DATABASE_URL) into a standby backup DB (BACKUP_DATABASE_URL)."

    def add_arguments(self, parser):
        parser.add_argument("--source-url", default="", help="Override primary PostgreSQL URL (defaults to DATABASE_URL env var).")
        parser.add_argument("--target-url", default="", help="Override backup PostgreSQL URL (defaults to BACKUP_DATABASE_URL env var).")
        parser.add_argument("--dry-run", action="store_true", help="Inspect connectivity and row counts without modifying the backup DB.")
        parser.add_argument("--skip-migrate", action="store_true", help="Skip running Django migrate on the backup DB before copying rows.")

    def handle(self, *args, **options):
        src_url = _normalize_pg_url(options["source_url"] or os.environ.get("DATABASE_URL", ""))
        dst_url = _normalize_pg_url(options["target_url"] or os.environ.get("BACKUP_DATABASE_URL", ""))

        if not src_url or not src_url.startswith(("postgres://", "postgresql://")):
            raise CommandError("Primary DATABASE_URL (PostgreSQL) is missing or invalid.")
        if not dst_url or not dst_url.startswith(("postgres://", "postgresql://")):
            raise CommandError("BACKUP_DATABASE_URL (PostgreSQL) is missing or invalid.")

        sp = urlparse(src_url)
        dp = urlparse(dst_url)
        if src_url == dst_url or (sp.hostname, sp.port, sp.username, sp.path) == (dp.hostname, dp.port, dp.username, dp.path):
            raise CommandError("Refusing to sync: primary and backup database targets point to the same database.")

        self.stdout.write(f"Primary DB : {_mask_url(src_url)}")
        self.stdout.write(f"Backup DB  : {_mask_url(dst_url)}")

        if options["dry_run"]:
            with psycopg.connect(src_url, prepare_threshold=None) as src, psycopg.connect(
                dst_url, prepare_threshold=None
            ) as dst:
                src_tables = _list_public_tables(src)
                dst_tables = _list_public_tables(dst)
                src_counts = _count_rows(src, src_tables)
                dst_counts = _count_rows(dst, dst_tables)
                for t in sorted(set(src_tables) | set(dst_tables)):
                    sc = src_counts.get(t, -1)
                    dc = dst_counts.get(t, -1)
                    if sc > 0 or dc > 0:
                        self.stdout.write(f"  {t:40s} primary={sc:6d}  backup={dc:6d}")
            self.stdout.write(self.style.SUCCESS("Dry-run complete (no changes written to backup DB)."))
            return

        if not options["skip_migrate"]:
            self.stdout.write("Applying Django migrations on backup DB...")
            env = os.environ.copy()
            env["DATABASE_URL"] = dst_url
            manage_py = str(settings.BASE_DIR / "manage.py")
            res = subprocess.run(
                [sys.executable, manage_py, "migrate", "--noinput"],
                env=env,
                cwd=str(settings.BASE_DIR),
                capture_output=True,
                text=True,
            )
            if res.returncode != 0:
                raise CommandError(f"Backup DB migrate failed:\n{res.stdout}\n{res.stderr}")

        with psycopg.connect(src_url, prepare_threshold=None) as src, psycopg.connect(
            dst_url, prepare_threshold=None
        ) as dst:
            src_tables = _list_public_tables(src)
            dst_tables = _list_public_tables(dst)
            missing_in_dst = [t for t in src_tables if t not in set(dst_tables)]
            if missing_in_dst:
                raise CommandError(f"Backup DB is missing tables: {missing_in_dst}")

            src_counts = _count_rows(src, src_tables)
            if src_counts.get("auth_user", 0) == 0:
                raise CommandError("Refusing to overwrite backup DB: primary DB auth_user table has 0 rows.")

            copy_tables = _topo_sort_tables(
                dst, [t for t in src_tables if t in set(dst_tables) and t != "django_migrations"]
            )

            with dst.transaction():
                with dst.cursor() as dcur:
                    dcur.execute("SET CONSTRAINTS ALL DEFERRED")
                    if copy_tables:
                        trunc_stmt = sql.SQL("TRUNCATE TABLE {} RESTART IDENTITY CASCADE").format(
                            sql.SQL(", ").join(sql.SQL("public.{}").format(sql.Identifier(t)) for t in copy_tables)
                        )
                        dcur.execute(trunc_stmt)

                    for t in copy_tables:
                        if src_counts[t] == 0:
                            continue
                        src_cols = _get_table_columns(src, t)
                        dst_cols = set(_get_table_columns(dst, t))
                        cols = [c for c in src_cols if c in dst_cols]
                        col_idents = sql.SQL(", ").join(sql.Identifier(c) for c in cols)
                        copy_out = sql.SQL("COPY public.{} ({}) TO STDOUT").format(sql.Identifier(t), col_idents)
                        copy_in = sql.SQL("COPY public.{} ({}) FROM STDIN").format(sql.Identifier(t), col_idents)
                        with src.cursor().copy(copy_out) as src_copy, dcur.copy(copy_in) as dst_copy:
                            for chunk in src_copy:
                                dst_copy.write(chunk)

                    dcur.execute(
                        """
                        SELECT table_name, column_name, pg_get_serial_sequence(format('public.%I', table_name), column_name) AS seq
                        FROM information_schema.columns
                        WHERE table_schema = 'public'
                          AND pg_get_serial_sequence(format('public.%I', table_name), column_name) IS NOT NULL
                        """
                    )
                    for tbl, col, seq in dcur.fetchall():
                        dcur.execute(
                            sql.SQL(
                                "SELECT setval(%s, COALESCE((SELECT MAX({}) FROM public.{}), 1), "
                                "(SELECT COUNT(*) > 0 FROM public.{}))"
                            ).format(sql.Identifier(col), sql.Identifier(tbl), sql.Identifier(tbl)),
                            (seq,),
                        )

            new_dst_counts = _count_rows(dst, copy_tables)
            mismatches = [t for t in copy_tables if src_counts[t] != new_dst_counts[t]]
            if mismatches:
                raise CommandError(f"Row count mismatch after backup sync: {mismatches}")

            total_rows = sum(new_dst_counts.values())
            self.stdout.write(
                self.style.SUCCESS(
                    f"Backup sync complete: {len(copy_tables)} tables ({total_rows} rows) mirrored to backup DB."
                )
            )
