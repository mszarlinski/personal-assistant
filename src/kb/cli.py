"""The `kb` commands."""

import json
import logging
import os
import signal
import socket
import threading
from collections.abc import Callable
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path, PurePath
from typing import Annotated, Literal

import httpx
import psycopg
import typer
import uvicorn
from opensearchpy.exceptions import OpenSearchException
from typer.core import TyperGroup

from kb.access.apply import ApplyResult, apply_company, apply_private, load_company
from kb.access.company import Company
from kb.access.paths import ConfigError, has_control
from kb.access.private_rules import PrivateRules
from kb.api.app import create_app
from kb.api.tokens import issue
from kb.connectors.base import RetryLater
from kb.connectors.filesystem import FilesystemConnector
from kb.evaluation import (
    ALLOWED,
    MAX_DROP,
    METRICS,
    TOP,
    Answer,
    EvaluationError,
    Report,
    baseline,
    drops,
    evaluate,
    in_split,
)
from kb.ingest.content import SUPPORTED
from kb.search.index import (
    IndexRefused,
    connect_opensearch,
    create_index,
    index_is_current,
    rebuild,
)
from kb.search.query import MAX_LIMIT
from kb.settings import Settings, SettingsError, api_port, config_dir, load_settings
from kb.storage.db import connect, migrate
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
        except (Problem, ConfigError, EvaluationError, IndexRefused) as e:
            message = str(e)
        except SettingsError as e:
            message = f"{e}. See .env.example."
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


def _database(settings: Settings) -> psycopg.Connection:
    """Used in a `with` block, which commits at its end: print success only after it."""
    return connect(settings, connect_timeout=CONNECT_TIMEOUT)


# Config files


def _read_config[T](name: str, parse: Callable[[str], T], prefix: str = "") -> T:
    """Read and parse one config file. The prefix starts the message of any problem."""
    path = config_dir() / name
    try:
        return parse(path.read_text(encoding="utf-8"))
    except FileNotFoundError:
        problem = f"{path} doesn't exist. Start from {name}.example."
    except (OSError, UnicodeDecodeError) as e:
        problem = f"{path} can't be read as text ({type(e).__name__})"
    except ConfigError as e:
        problem = f"{name}: {e}"
    raise Problem(prefix + problem)


def _parse_company(text: str) -> Company:
    return Company.parse(text, config_dir())


def _print_applied(what: str, result: ApplyResult) -> None:
    purged = _count(result.purged, "document")
    typer.echo(f"{what} applied (revision {result.revision}), {purged} purged.")


@company_app.command("apply")
def company_apply() -> None:
    """Check company.yaml and put it into effect."""
    settings = load_settings()
    company = _read_config("company.yaml", _parse_company, prefix="Nothing changed: ")
    with _database(settings) as conn:
        result = apply_company(conn, company)
    _print_applied("Company config", result)
    for warning in company.warnings:
        _warn(warning)


@private_app.command("apply")
def private_apply() -> None:
    """Check private.yaml and put it into effect. Files it covers are hidden at once."""
    settings = load_settings()
    rules = _read_config("private.yaml", PrivateRules.parse, prefix="Nothing changed: ")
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
    company = _read_config("company.yaml", _parse_company)
    rules = _read_config("private.yaml", PrivateRules.parse)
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
    settings = load_settings()
    with _database(settings) as conn:
        migrate(conn)
    with connect_opensearch(settings) as os_client:
        create_index(os_client, settings.index_name)
        current = index_is_current(os_client, settings.index_name)
    typer.echo("The database tables and the search index are ready.")
    if not current:
        typer.echo("The index is from an earlier version. `kb worker` rebuilds it when it starts.")


@app.command()
def worker() -> None:
    """Keep the index up to date until stopped with Ctrl-C."""
    settings = load_settings()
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
    settings = load_settings()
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
    settings = load_settings()
    with _database(settings) as conn:
        known = conn.execute("select 1 from users where id = %s", (user,)).fetchone()
    if not known:
        raise Problem(f"There is no user {user!r} in the company config that was last applied.")
    typer.echo(issue(settings.token_secret, user))


@app.command()
def search(query: str) -> None:
    """Search as the user whose token is in KB_TOKEN."""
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
    with _database(load_settings()) as conn:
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
    settings = load_settings()
    try:
        with _database(settings) as conn, connect_opensearch(settings) as os_client:
            queued = rebuild(conn, os_client, settings.index_name)
    except (psycopg.Error, OpenSearchException) as e:
        raise Problem(
            f"The rebuild failed ({type(e).__name__}) and search may find nothing. Check that"
            " Postgres and OpenSearch run, then run `kb index rebuild` again."
        ) from None
    typer.echo(f"The index is empty and {_count(queued, 'document')} queued. The worker fills it.")


# Evaluation


@app.command("eval")
def evaluation(
    folder: Annotated[
        Path, typer.Argument(help="Holds the documents, company.yaml, private.yaml, questions.yaml")
    ] = Path("eval/handbook"),
    split: Annotated[
        Literal["all", "tune", "check"], typer.Option(help="Score only these questions")
    ] = "all",
    save: Annotated[bool, typer.Option("--save", help="Keep the scores as the baseline")] = False,
) -> None:
    """Score search with the questions of a folder, and compare with its saved baseline.

    Fails if anyone is shown a document they must not see, or if a language got worse.
    """
    settings = load_settings()
    logging.basicConfig(handlers=[logging.NullHandler()])  # document IDs are for no log either
    path = folder / "baseline.json"
    saved = _read_baseline(path)
    report = evaluate(settings, folder)
    current = baseline(report)
    comparable = saved is not None and saved["questions"] == current["questions"]
    old = saved["scores"][split] if comparable else None
    new = current["scores"][split]

    leaked = _print_leaks(report.answers)
    if not new:
        raise Problem("Nothing was scored: no question here has a right document.")
    answers = in_split(report.answers, split)
    _print_unread(report)
    _print_scores(new, old)
    if saved is None:
        typer.echo("There is no baseline to compare with. --save keeps these scores as one.")
    elif not comparable:
        typer.echo(
            "NOT COMPARED: the questions have changed since the baseline was saved."
            " --save keeps these scores as the new one."
        )
    elif saved["documents"] != current["documents"]:
        typer.echo(
            "The documents or access rules changed since the baseline,"
            " so a difference may not come from search."
        )
    worse = drops(new, old) if comparable else []
    for language, metric, before, now in worse:
        typer.echo(
            f"WORSE: {metric} for {language} fell from {before:.3f} to {now:.3f}."
            f" At most {MAX_DROP} is accepted."
        )
    _print_questions(answers)

    if leaked:
        if save:
            typer.echo("The baseline was not saved, because of the forbidden results.", err=True)
        raise typer.Exit(1)
    if save:
        path.write_text(json.dumps(current, indent=2) + "\n", encoding="utf-8")
        typer.echo("\nSaved as the new baseline.")
    elif worse:
        raise typer.Exit(1)


def _read_baseline(path: Path) -> dict | None:
    try:
        saved = json.loads(path.read_text(encoding="utf-8"))
        _ = (
            saved["questions"],
            saved["documents"],
            [saved["scores"][split] for split in ("all", *ALLOWED["split"])],
        )
    except FileNotFoundError:
        return None
    except (OSError, ValueError, KeyError, TypeError):
        raise Problem(f"{path} is damaged. Restore it, or delete it and use --save.") from None
    return saved


def _print_leaks(answers: list[Answer]) -> bool:
    leaks = [(a.question, name) for a in answers for name in a.leaks]
    if leaks:
        typer.echo(f"FORBIDDEN: {_count(len(leaks), 'result')} that the user must not see.")
    for question, name in leaks:
        typer.echo(_plain(f"{question.user} was shown {name} (question {question.id})"))
    if leaks:
        typer.echo()
    return bool(leaks)


def _print_unread(report: Report) -> None:
    if report.unread:
        reasons = ", ".join(f"{reason} {n}" for reason, n in report.unread.items())
        typer.echo(f"Files skipped or not read: {sum(report.unread.values())} ({reasons})")
        typer.echo()


def _print_scores(new: dict, old: dict | None) -> None:
    """One line for all questions, each language and each kind, with the change in brackets."""
    typer.echo(f"{'':16}{'questions':>9}" + "".join(f"  {metric:<14}" for metric in METRICS))
    for name, row in new.items():
        line = f"{name:16}{row['questions']:>9}"
        for metric in METRICS:
            cell = f"{row[metric]:.3f}"
            if old:
                change = round(row[metric] - old[name][metric], 3) + 0.0  # never "-0.000"
                cell += f" ({change:+.3f})"
            line += f"  {cell:<14}"
        typer.echo(line.rstrip())


def _print_questions(answers: list[Answer]) -> None:
    """The questions to look into, by ID."""
    missed = []
    for a in answers:
        found = len(set(a.question.relevant).intersection(a.shown[:TOP]))
        if found < len(a.question.relevant):
            q = a.question
            missed.append(f"{q.id} ({q.language}, {q.kind}): {found} of {len(q.relevant)}")
    typer.echo(f"\nRight documents not all in the first {TOP}: {_count(len(missed), 'question')}")
    for line in missed:
        typer.echo(f"  {_plain(line)}")
    unanswered = [a for a in answers if not a.question.relevant]
    typer.echo(f"\nWithout a right document, and their results: {len(unanswered)}")
    for a in unanswered:
        number = f"{MAX_LIMIT} or more" if len(a.shown) == MAX_LIMIT else len(a.shown)
        typer.echo(f"  {_plain(a.question.id)} ({a.question.language}): {number}")
