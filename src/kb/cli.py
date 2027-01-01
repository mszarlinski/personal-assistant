"""The `kb` commands."""

import logging
import os
import signal
import socket
import threading
from collections.abc import Iterator
from concurrent.futures import ThreadPoolExecutor
from contextlib import closing, contextmanager
from pathlib import PurePath

import httpx
import psycopg
import typer
import uvicorn
from opensearchpy import OpenSearch
from opensearchpy.exceptions import OpenSearchException
from typer.core import TyperGroup

from kb.api import create_app
from kb.apply import ApplyResult, apply_company, apply_private, load_company
from kb.company import Company
from kb.connectors.base import RetryLater
from kb.connectors.filesystem import FilesystemConnector
from kb.content import SUPPORTED
from kb.db import connect, migrate
from kb.paths import ConfigError, has_control
from kb.private_rules import PrivateRules
from kb.projection import create_index, rebuild
from kb.settings import Settings, api_port, config_dir, load_settings
from kb.tokens import issue
from kb.worker import AlreadyRunning, run_worker

HOST = "127.0.0.1"
CONNECT_TIMEOUT = 5  # seconds
SEARCH_TIMEOUT = 30
STOP_TIMEOUT = 10  # a worker still busy after this is ended; the next one redoes unfinished jobs


class Problem(Exception):
    """Something the person running the command can fix. The message is shown to them."""


class _Commands(TyperGroup):
    """Shows expected problems as one line, without a traceback."""

    def invoke(self, ctx):
        try:
            return super().invoke(ctx)
        except (Problem, ConfigError) as e:
            message = str(e)
        except psycopg.errors.UndefinedTable:
            message = "The database has no tables yet. Run `kb init` first."
        except psycopg.Error as e:
            message = (
                f"Postgres failed ({type(e).__name__}). Start it with"
                " `docker compose up -d --wait`, and check KB_DATABASE_URL."
            )
        except OpenSearchException as e:
            message = (
                f"OpenSearch failed ({type(e).__name__}). Start it with"
                " `docker compose up -d --wait`, and check KB_OPENSEARCH_URL."
            )
        typer.echo(_plain(message), err=True)
        raise typer.Exit(1)


app = typer.Typer(
    cls=_Commands,
    no_args_is_help=True,
    add_completion=False,
    pretty_exceptions_enable=False,
    help="Search company files, with permissions and private files respected.",
)
company_app = typer.Typer(no_args_is_help=True, help="Users, groups and folders.")
private_app = typer.Typer(no_args_is_help=True, help="Files that must never be indexed.")
index_app = typer.Typer(no_args_is_help=True, help="The search index.")
app.add_typer(company_app, name="company")
app.add_typer(private_app, name="private")
app.add_typer(index_app, name="index")


def _plain(text: str) -> str:
    """One line without control characters, which could change what the terminal shows."""
    return " ".join("".join(" " if has_control(c) else c for c in text).split())


def _warn(text: str) -> None:
    typer.echo(f"Warning: {_plain(text)}", err=True)


def _count(number: int, noun: str) -> str:
    return f"{number} {noun}{'' if number == 1 else 's'}"


@contextmanager
def _setting_problems() -> Iterator[None]:
    try:
        yield
    except ValueError as e:
        raise Problem(f"{e}. See .env.example.") from None


def _settings() -> Settings:
    with _setting_problems():
        return load_settings()


def _database(settings: Settings) -> psycopg.Connection:
    """Used in a `with` block, which commits at its end: print success only after it."""
    return connect(settings, connect_timeout=CONNECT_TIMEOUT)


def _opensearch(settings: Settings) -> closing[OpenSearch]:
    return closing(OpenSearch(hosts=[settings.opensearch_url], max_retries=0))


# Config files


def _read_config(name: str) -> str:
    path = config_dir() / name
    try:
        return path.read_text(encoding="utf-8")
    except FileNotFoundError:
        raise Problem(f"{path} doesn't exist. Start from {name}.example.") from None
    except (OSError, UnicodeDecodeError) as e:
        raise Problem(f"{path} can't be read as text ({type(e).__name__})") from None


def _read_company() -> Company:
    text = _read_config("company.yaml")
    try:
        return Company.parse(text, config_dir())
    except ConfigError as e:
        raise Problem(f"company.yaml: {e}") from None


def _read_private() -> PrivateRules:
    text = _read_config("private.yaml")
    try:
        return PrivateRules.parse(text)
    except ConfigError as e:
        raise Problem(f"private.yaml: {e}") from None


@contextmanager
def _nothing_changed() -> Iterator[None]:
    try:
        yield
    except Problem as e:
        raise Problem(f"Nothing changed: {e}") from None


def _print_applied(what: str, result: ApplyResult) -> None:
    purged = _count(result.purged, "document")
    typer.echo(f"{what} applied (revision {result.revision}), {purged} purged.")


@company_app.command("apply")
def company_apply() -> None:
    """Check company.yaml and put it into effect."""
    settings = _settings()
    with _nothing_changed():
        company = _read_company()
    with _database(settings) as conn:
        result = apply_company(conn, company)
    _print_applied("Company config", result)
    for warning in company.warnings:
        _warn(warning)


@private_app.command("apply")
def private_apply() -> None:
    """Check private.yaml and put it into effect. Files it covers are hidden at once."""
    settings = _settings()
    with _nothing_changed():
        rules = _read_private()
    with _database(settings) as conn:
        result = apply_private(conn, rules)
        stored = load_company(conn)
    _print_applied("Private rules", result)
    if stored is None:
        _warn("there is no company config yet, so the rules were not compared with any files")
        return
    paths = _list_paths(stored[0])
    for entry in rules.unmatched(paths):
        _warn(f"private rule {entry!r} matches no file in the connected folders. Is it misspelt?")


def _list_paths(company: Company) -> list[str]:
    """Every file in the connected folders, private ones too. Lists folders but opens no file.

    Hidden files and key files are left out, because they are always excluded.
    """
    paths = []
    for connection in company.connections:
        try:
            listing = FilesystemConnector(connection, PrivateRules([], [])).list_items()
        except RetryLater:
            _warn(f"the folder of connection {connection.name!r} could not be checked")
            continue
        paths += [item.source_id for item in listing.items]
        for path in listing.unreadable:
            _warn(f"{path} could not be checked")
        if listing.private_count:  # no rule applies here, so this is the only reason left
            names = _count(listing.private_count, "name")
            _warn(f"{names} with control characters in {connection.name!r} will be skipped")
    return paths


@private_app.command("preview")
def private_preview() -> None:
    """List what would be indexed and skipped, using both files on disk. Opens no file."""
    company, rules = _read_company(), _read_private()
    indexed, private, unsupported = [], [], []
    for path in _list_paths(company):
        if rules.is_private(path):
            private.append(path)
        elif PurePath(path).suffix.lower() in SUPPORTED:
            indexed.append(path)
        else:
            unsupported.append(path)
    for heading, paths in (
        ("Would be indexed", indexed),
        ("Private, skipped", private),
        ("Unsupported type, skipped", unsupported),
    ):
        typer.echo(f"{heading}: {len(paths)}")
        for path in paths:
            typer.echo(f"  {_plain(path)}")


# Everything else


@app.command()
def init() -> None:
    """Create the database tables and the search index. Harmless to repeat."""
    settings = _settings()
    with _database(settings) as conn:
        migrate(conn)
    with _opensearch(settings) as os_client:
        create_index(os_client, settings.index_name)
    typer.echo("The database tables and the search index are ready.")


@app.command()
def worker() -> None:
    """Keep the index up to date until stopped with Ctrl-C."""
    settings = _settings()
    logging.basicConfig(level=logging.WARNING, format="%(asctime)s %(levelname)s %(message)s")
    logging.getLogger("kb").setLevel(logging.INFO)
    stop = threading.Event()

    def give_up() -> None:
        typer.echo("The worker was still busy and was ended. Run `kb index rebuild`.", err=True)
        os._exit(1)

    def request_stop(*_) -> None:
        stop.set()
        timer = threading.Timer(STOP_TIMEOUT, give_up)
        timer.daemon = True
        timer.start()

    signal.signal(signal.SIGINT, request_stop)
    signal.signal(signal.SIGTERM, request_stop)
    # In its own thread, because a signal handler must not set an event its own thread waits for.
    with ThreadPoolExecutor(1) as pool:
        try:
            pool.submit(run_worker, settings, stop).result()
        except AlreadyRunning:
            raise Problem("Another worker is already running.") from None


@app.command()
def api() -> None:
    """Serve the search API on this machine until stopped with Ctrl-C."""
    settings = _settings()
    try:
        listener = socket.create_server((HOST, settings.api_port))
    except OSError:
        raise Problem(
            f"Port {settings.api_port} can't be used; it may be taken. Set KB_API_PORT to another."
        ) from None
    # The access log would record full URLs, and with them a query sent there by mistake.
    config = uvicorn.Config(create_app(settings), access_log=False)
    typer.echo(f"Listening on http://{HOST}:{settings.api_port}. Stop with Ctrl-C.")
    with listener:
        uvicorn.Server(config).run(sockets=[listener])


@app.command()
def token(user: str) -> None:
    """Print a token for a user of the company config. It is valid for 12 hours."""
    settings = _settings()
    with _database(settings) as conn:
        known = conn.execute("select 1 from users where id = %s", (user,)).fetchone()
    if not known:
        raise Problem(f"There is no user {user!r} in the company config that was last applied.")
    typer.echo(issue(settings.token_secret, user))


@app.command()
def search(query: str) -> None:
    """Search as the user whose token is in KB_TOKEN."""
    with _setting_problems():
        url = f"http://{HOST}:{api_port()}"
    user_token = os.environ.get("KB_TOKEN", "").strip()
    if not user_token:
        raise Problem("KB_TOKEN is not set. Use: export KB_TOKEN=$(uv run kb token USER)")
    if not (user_token.isascii() and user_token.isprintable()):
        raise Problem("KB_TOKEN is not a token. Use: export KB_TOKEN=$(uv run kb token USER)")
    try:
        response = httpx.post(
            f"{url}/search",
            json={"query": query},
            headers={"Authorization": f"Bearer {user_token}"},
            timeout=SEARCH_TIMEOUT,
            trust_env=False,  # never through a proxy
        )
    except UnicodeEncodeError:
        raise Problem("The query contains an invalid character.") from None
    except httpx.HTTPError:
        raise Problem(f"The API doesn't answer at {url}. Start it with `kb api`.") from None
    for result in _results(response, url):
        typer.echo(_plain(result["title"]))
        typer.echo(f"  {_plain(result['link'])}")
        typer.echo(f"  {_plain(result['snippet'])}")


def _results(response: httpx.Response, url: str) -> list[dict]:
    status = response.status_code
    if status == 401:
        raise Problem("KB_TOKEN is invalid or expired. Get a new one with `kb token USER`.")
    if status == 503:
        raise Problem("Search is unavailable: Postgres or OpenSearch doesn't answer.")
    try:
        body = response.json()
        if status == 422:
            raise Problem(f"The search was refused: {body['detail']}")
        if status == 200:
            results = body["results"]
            if not results:
                typer.echo("No results.")
            return results
    except (ValueError, KeyError, TypeError):
        pass  # not the search API
    raise Problem(f"Unexpected answer from {url} (status {status}). Is KB_API_PORT right?")


@app.command()
def status() -> None:
    """Show connections, documents by state and failed jobs by reason."""
    with _database(_settings()) as conn:
        connections = conn.execute("select * from connections order by name").fetchall()
        documents = conn.execute(
            "select state, count(*) as n from documents group by state order by state"
        ).fetchall()
        failed = conn.execute(
            "select error, count(*) as n from jobs where state = 'failed' group by error"
            " order by error"
        ).fetchall()
    typer.echo("Connections:")
    for c in connections:
        detail = f" ({c['detail']})" if c["detail"] else ""
        at = c["last_success_at"]
        success = f"{at.astimezone():%Y-%m-%d %H:%M:%S}" if at else "never"
        typer.echo(f"  {c['name']}: {c['status']}{detail}, last success: {success}")
    if not connections:
        typer.echo("  nothing scanned yet")
    typer.echo("Documents:")
    for d in documents:
        typer.echo(f"  {d['state']}: {d['n']}")
    if not documents:
        typer.echo("  none")
    typer.echo("Failed jobs:")
    for f in failed:
        typer.echo(f"  {f['error']}: {f['n']}")
    if not failed:
        typer.echo("  none")


@index_app.command("rebuild")
def index_rebuild() -> None:
    """Empty the search index and queue every document to be added again."""
    settings = _settings()
    try:
        with _database(settings) as conn, _opensearch(settings) as os_client:
            queued = rebuild(conn, os_client, settings.index_name)
    except (psycopg.Error, OpenSearchException) as e:
        raise Problem(
            f"The rebuild failed ({type(e).__name__}) and search may find nothing. Check that"
            " Postgres and OpenSearch run, then run `kb index rebuild` again."
        ) from None
    typer.echo(f"The index is empty and {_count(queued, 'document')} queued. The worker fills it.")
