# Step 1: Local Files to Keyword Search Implementation Plan

> **For agentic workers:** REQUIRED SUB-SKILL: Use superpowers:subagent-driven-development (recommended) or superpowers:executing-plans to implement this plan task-by-task. Steps use checkbox (`- [ ]`) syntax for tracking.

**Goal:** Index local folders and let a simulated user search them by keyword through an API and CLI, never seeing private or unpermitted files.

**Architecture:** A worker scans folders, stores content and permissions in Postgres (the truth), and projects them into OpenSearch (a rebuildable copy). Search filters in OpenSearch, then rechecks every candidate against Postgres. A projection job always re-reads Postgres and makes OpenSearch match, so replays and reordering are harmless.

**Tech Stack:** Python 3.14, uv, FastAPI, Typer, psycopg 3, opensearch-py 3, PyJWT, PyYAML, pytest, Hypothesis, Postgres 17, OpenSearch 3, Docker Compose.

**Spec:** `docs/superpowers/specs/2026-12-30-knowledge-search-platform-design.md` (build order, step 1)

## Global Constraints

- Private always wins; rules are checked before a file is opened and again before its content is stored.
- With no private rules ever applied, nothing is indexed.
- Anything missing or ambiguous means no access.
- Postgres is the truth. If it is unavailable, search fails; it never returns unchecked results.
- The user comes from a signed token, never from a request parameter.
- Logs contain document IDs and reason codes, never titles, paths, text or queries.
- Symlinks are never followed.
- No AI model or outside service is contacted. All ports bind to `127.0.0.1`.
- `config/*.yaml` and `.env` are git-ignored; only `*.example` versions are committed.
- Use only `sample/` and generated files in development. Never point a test or a debugging session at the owner's own files.
- Images are pinned: `postgres:17.12`, `opensearchproject/opensearch:3.10.1`. Python packages are pinned by `uv.lock`.

## Acceptance loop (applies to every task)

Acceptance tests say what the design promises. The other tests in each task say how the code works. Acceptance tests live in `tests/acceptance/test_task_NN.py`, one test per ID (`test_AT_3_1_...`), with the design sentence it checks as its docstring.

1. **Write** the task's acceptance tests from its table before any implementation, using only the names in Interfaces, never internals.
2. **Lock** them: run `scripts/accept N` and see them fail for the expected reason, commit them alone, and tag the commit `accept-NN`.
3. **Loop:** implement, run `scripts/accept N`, read the failures, fix the code, repeat.
4. **Done** only when `scripts/accept N` passes, which includes every earlier task's tests, so regressions show up immediately.

Rules for the implementing agent:
- Never edit, skip or weaken a locked acceptance test, or special-case code to satisfy one. `scripts/accept` fails if a locked file differs from its tag.
- If a test looks wrong or contradicts the design, stop and ask the owner. An agreed change gets its own commit and moves the tag.
- After 5 runs in a row with no additional test passing, stop and report the failing IDs, what was tried and the best current explanation.

`scripts/accept N` prints one line per ID, `PASS` or `FAIL` with the assertion message, then a summary. It exits 0 only if everything passed and nothing was skipped.

## Changes made during implementation

These override the task text below.

- **OpenSearch heap** is 512 MB, not 1 GB, to fit small Docker installations.
- **Purges first:** `claim(conn, 'project')` takes jobs of purged documents before any others, so a large import can't delay a purge.
- **`jobs.enqueue`** is created in Task 3 and is the only place that inserts jobs.
- **Private patterns** are resolved to real paths too, not only plain entries. Duplicate YAML keys and patterns that can't work as written are rejected.
- **A group with no members** gives a warning, not an error, so removing someone from a group always takes effect. An access folder that doesn't exist also gives a warning. Task 10's commands print these warnings.
- **Modules:** `src/kb` was arranged in modules after Task 10; see File Structure. The tasks below name the old files: `sync.py` is now `ingest/scan.py`, `ingest.py` is `ingest/reader.py`, `projection.py` is `search/index.py`, `search.py` is `search/query.py` and `api.py` is `api/app.py`. The other files kept their names. Only the import lines of the locked acceptance tests changed, with the owner's approval.
- **Finish:** after Task 10 come a full review, a simplification pass with the locked acceptance tests unchanged, and a second full review. The step ends as a pull request.

## Deferred, on purpose

| Item | Step |
|------|------|
| PDF, DOCX, XLSX (recorded as `unsupported_type` for now) | 2 |
| Embeddings, hybrid search, evaluation | 2 |
| Chat | 3 |
| `changes(cursor)` on the connector interface; the filesystem scan is authoritative and doesn't need it | 4 |
| Metrics, the explain command, process-kill crash tests | 5 |

## Review Focus

1. **An unreadable subfolder** (common on macOS when the terminal lacks permission): its documents stay indexed and the connection reports a warning; it is not mistaken for deletion. Task 5.
2. **A file edited, replaced or deleted between scan and read:** no crash and no wrong content; the next scan settles it. Task 6.
3. **A `.txt` file that isn't text** (binary, bad encoding, NUL bytes, which Postgres rejects): skipped with a reason; other files continue. Task 4.
4. **Awkward queries** (blank, very long, `"`, `*`, `AND (`): a clear validation error or ordinary results, never a server error. Task 8.
5. **Accented names and text** (`Zażółć.md`, composed or decomposed): private rules match either form, and searching `zazolc` finds the text. Tasks 2 and 7.

## File Structure

```
compose.yaml, pyproject.toml, uv.lock, .gitignore, .env.example, README.md
config/company.yaml.example, config/private.yaml.example
sample/                     handmade documents
src/kb/
  settings.py               environment settings
  storage/                  Postgres
    schema.sql, db.py       tables and connections
    jobs.py                 job queue
  access/                   who may see what
    paths.py                path normalisation
    private_rules.py        parse and match private rules
    company.py              parse users, groups, folders, access
    apply.py                store either config and update documents in one transaction
  connectors/               sources of files
    base.py                 Connector protocol and item types
    filesystem.py           local folders
  ingest/                   getting files in
    content.py              parse and chunk
    scan.py                 compare a scan with Postgres
    reader.py               read, parse, store
  search/                   finding text
    index.py                make OpenSearch match Postgres
    query.py                query, final check, audit
  api/                      the HTTP API
    app.py                  endpoints
    tokens.py               signed tokens
  cli.py, worker.py         the commands and the worker
scripts/accept              runs and protects the acceptance tests
tests/acceptance/           one locked file per task
tests/conftest.py           shared fixtures
tests/unit/                 no services needed
tests/integration/          real Postgres and OpenSearch
```

## Data model (used by every task)

```sql
create table config (            -- one row each for 'private' and 'company'
  kind text primary key check (kind in ('private','company')),
  body jsonb not null, revision bigint not null, applied_at timestamptz not null default now());
create table users (id text primary key, email text unique not null);
create table memberships (user_id text references users on delete cascade, group_id text, primary key (user_id, group_id));
create table connections (
  name text primary key, status text not null,   -- 'ok' | 'warning' | 'error'
  detail text, last_success_at timestamptz);
create table documents (
  id uuid primary key, connection text not null,
  source_id text, title text, link text,         -- null once purged
  modified_at timestamptz, seen_fingerprint text,
  state text not null check (state in ('pending','indexed','skipped','failed','purged')),
  reason text, access text[] not null default '{}',
  version bigint not null default 1);
create table chunks (document_id uuid references documents on delete cascade, ordinal int, text text not null, primary key (document_id, ordinal));
create table jobs (
  id bigserial primary key, kind text not null check (kind in ('ingest','project')),
  document_id uuid not null references documents on delete cascade,
  state text not null default 'queued' check (state in ('queued','running','failed')),
  attempts int not null default 0, run_after timestamptz not null default now(), error text);
create unique index one_queued_job on jobs (document_id, kind) where state = 'queued';
create table audit (id bigserial primary key, at timestamptz not null default now(), user_id text not null, query text not null, returned uuid[] not null, dropped int not null);
```

- `documents.id = uuid5(KB_NAMESPACE, f"{connection}:{source_id}")`, where `KB_NAMESPACE` is a constant UUID in `db.py`. A purged row keeps only its ID, connection, state and version: the content-free marker.
- Every change to a document's content, access or state increases `version` and queues a `project` job in the same transaction.
- `access` holds principals: `group:finance`, `user:ana`.
- Lock order everywhere: `config` rows, then `documents`, then `jobs`. Writers of config take `for update`; readers that go on to write documents take `for share`.

---

### Task 1: Project skeleton with running services

**Files:**
- Create: `pyproject.toml`, `compose.yaml`, `.gitignore`, `.env.example`, `src/kb/__init__.py`, `src/kb/settings.py`, `src/kb/schema.sql`, `src/kb/db.py`, `tests/conftest.py`, `scripts/accept`
- Test: `tests/integration/test_services.py`

**Interfaces:**
- Produces: `Settings(database_url: str, opensearch_url: str, index_name: str, token_secret: str, config_dir: Path)` and `load_settings() -> Settings`; `connect(settings) -> psycopg.Connection` (dict rows); `migrate(conn) -> None`; `document_id(connection: str, source_id: str) -> UUID`; pytest fixtures `settings`, `conn`, `os_client`

**Acceptance tests** (`tests/acceptance/test_task_01.py`):

| ID | Must be true | From the design |
|----|--------------|-----------------|
| AT-1.1 | Postgres and OpenSearch are healthy and listen only on `127.0.0.1` | Global Constraints |
| AT-1.2 | Setting up twice loses no data | Sync: replays are harmless |
| AT-1.3 | `scripts/accept` fails when a locked file has been edited, and when a test is skipped | Acceptance loop |

- [ ] **Step 1: Start Docker and create the repository**

Docker Desktop must be running (`docker info` shows a server version). Then `git init -b main`, commit the existing `docs/`, and `git switch -c step-1`.

- [ ] **Step 2: Create the project**

`uv init --package --name kb --python 3.14`, then `uv add fastapi uvicorn typer "psycopg[binary]" opensearch-py pyjwt pyyaml httpx` and `uv add --dev pytest hypothesis ruff`. Set `requires-python = ">=3.13"` (`glob.translate` needs it) and the script `kb = "kb.cli:app"`.

`.gitignore`: `.env`, `.venv/`, `config/*.yaml`, `__pycache__/`, `.pytest_cache/`, `.hypothesis/`.

- [ ] **Step 3: Write `compose.yaml`**

Postgres on `127.0.0.1:5432` and OpenSearch on `127.0.0.1:9200`, with named volumes and health checks. OpenSearch environment:

```yaml
discovery.type: single-node
DISABLE_SECURITY_PLUGIN: "true"
OPENSEARCH_JAVA_OPTS: "-Xms1g -Xmx1g"
# On a nearly full disk OpenSearch would otherwise make indexes read-only.
cluster.routing.allocation.disk.threshold_enabled: "false"
```

Security is disabled only because the port is reachable from this machine alone.

- [ ] **Step 4: Run `docker compose up -d --wait`**

Expected: both services healthy. If a container fails to start, stop and ask the owner to update Docker Desktop; don't downgrade the images.

- [ ] **Step 5: Write the fixtures and failing tests**

Fixtures use database `kb_test` and index `kb-test`, recreate both for each test, and fail (not skip) if a service is down.

```python
def test_migrate_twice_is_harmless(conn):
    migrate(conn)
    migrate(conn)
    assert conn.execute("select count(*) n from documents").fetchone()["n"] == 0


def test_opensearch_is_reachable(os_client):
    assert os_client.info()["version"]["number"].startswith("3.")


def test_document_id_is_stable():
    assert document_id("files", "/a/b.md") == document_id("files", "/a/b.md")
    assert document_id("files", "/a/b.md") != document_id("other", "/a/b.md")
```

Also write `scripts/accept` as the acceptance loop describes, and this task's acceptance tests. Lock them once the script exists. AT-1.3 tests the script against a temporary repository.

- [ ] **Step 6: Run `uv run pytest -v`; expect FAIL on missing imports**

- [ ] **Step 7: Implement `settings.py`, `schema.sql` (tables above, `if not exists`) and `db.py`**

Settings come from `KB_DATABASE_URL`, `KB_OPENSEARCH_URL`, `KB_INDEX_NAME` (default `kb`), `KB_TOKEN_SECRET` and `KB_CONFIG_DIR` (default `config`). A token secret under 32 characters is an error.

- [ ] **Accept: run `scripts/accept 1`; repeat the loop until it exits 0**
- [ ] **Step 8: Run `uv run pytest -v`; expect PASS. Commit: `chore: project skeleton with Postgres and OpenSearch`**

---

### Task 2: Private rules

**Files:**
- Create: `src/kb/paths.py`, `src/kb/private_rules.py`, `config/private.yaml.example`
- Test: `tests/unit/test_private_rules.py`

**Interfaces:**
- Produces: `normalise(path: str) -> str` (NFC, casefold, NFC); `PrivateRules.parse(text: str) -> PrivateRules` (raises `ConfigError(message)`, defined in `paths.py`); `rules.is_private(path: str) -> bool`; `rules.unmatched(paths: Iterable[str]) -> list[str]`; `rules.to_json() -> dict` and `PrivateRules.from_json(body) -> PrivateRules`; `is_builtin_excluded(relative_path: str) -> bool`

Rules:
- An entry containing `*` or `?` is a pattern. `*` stays within one folder name; `**` crosses folders. Use `glob.translate(p, recursive=True, include_hidden=True)`, first replacing `[` with `[[]` so brackets are literal.
- Any other entry is a path. Keep both its literal form and its `os.path.realpath`, so a rule written through a symlink still matches.
- An entry matches if it matches the path **or any parent folder**.
- Entries must start with `/`, `~/` or `**/`. Anything else is an error, because `hr/` alone is ambiguous.
- Unknown keys are errors. `files` is required, even if empty. `drive` is accepted and stored now, and enforced in step 4.

**Acceptance tests** (`tests/acceptance/test_task_02.py`):

| ID | Must be true | From the design |
|----|--------------|-----------------|
| AT-2.1 | Everything beneath a private folder is private, at any depth | Private always wins |
| AT-2.2 | `/HR/` and `/hr/`, and composed and decomposed accents, are treated alike | Matching |
| AT-2.3 | A rule written through a symlink protects the real file | Aliases |
| AT-2.4 | A malformed file is rejected with a reason and yields no rules | Invalid rules file |

- [ ] **Step 0: Write and lock the acceptance tests**, following the acceptance loop

- [ ] **Step 1: Write the failing tests**

```python
def rules(*files):
    return PrivateRules.parse(yaml.safe_dump({"private": {"files": list(files)}}))


@pytest.mark.parametrize(
    "entry,path,expected",
    [
        ("/c/hr/", "/c/hr/a.md", True),
        ("/c/hr", "/c/hr/deep/er/a.md", True),
        ("/c/hr", "/c/hr-public/a.md", False),
        ("/c/HR", "/c/hr/a.md", True),
        ("/c/a.md", "/c/a.md", True),
        ("**/*salary*", "/c/x/Salary.xlsx", True),
        ("**/*salary*", "/c/salary-2025/notes.md", True),  # parent folder matches
        ("/c/*.md", "/c/x/a.md", False),
        ("/c/[old]/", "/c/[old]/a.md", True),
        ("/c/Zaz\u0307o\u0301\u0142c\u0301", "/c/Za\u017c\u00f3\u0142\u0107/a.md", True),
    ],
)
def test_matching(entry, path, expected):
    assert rules(entry).is_private(path) is expected


@pytest.mark.parametrize(
    "text",
    [
        "",
        "private: {}",
        "private: {files: hr}",
        "private: {files: [hr/]}",
        "private: {files: [], fils: []}",
        "private: {files: [''] }",
        "private: [",
    ],
)
def test_invalid_files_are_rejected(text):
    with pytest.raises(ConfigError):
        PrivateRules.parse(text)


def test_empty_list_is_valid():
    assert not rules().is_private("/c/a.md")


def test_unmatched_lists_rules_that_hit_nothing():
    assert rules("/c/hr", "/c/typo").unmatched(["/c/hr/a.md"]) == ["/c/typo"]


@pytest.mark.parametrize(
    "rel,expected",
    [
        (".env", True),
        (".git/config", True),
        ("a/.hidden/b.md", True),
        ("server.pem", True),
        ("id_rsa", True),
        ("id_ed25519", True),
        ("a/b.md", False),
        ("keynote.md", False),
    ],
)
def test_builtin_exclusions(rel, expected):
    assert is_builtin_excluded(rel) is expected
```

Also add: a rule given through a symlinked folder (`tmp_path`) matches the real path, and `from_json(to_json())` matches the same paths.

- [ ] **Step 2: Run `uv run pytest tests/unit/test_private_rules.py -v`; expect FAIL**
- [ ] **Step 3: Implement.** Built-ins: any name starting with `.`, plus `*.pem`, `*.key`, `*.p12`, `*.pfx`, `id_rsa*`, `id_ed25519*`, `id_ecdsa*`, ignoring case.
- [ ] **Accept: run `scripts/accept 2`; repeat the loop until it exits 0**
- [ ] **Step 4: Run again; expect PASS. Commit: `feat: private file rules`**

---

### Task 3: Company config and applying both configs

**Files:**
- Create: `src/kb/company.py`, `src/kb/apply.py`, `config/company.yaml.example`
- Test: `tests/unit/test_company.py`, `tests/integration/test_apply.py`

**Interfaces:**
- Consumes: Tasks 1 and 2
- Produces: `Company.parse(text: str, base_dir: Path) -> Company` with `users: dict[str, User]`, `connections: list[FileConnection]`, and `to_json`/`from_json`; `FileConnection(name: str, root: str, access: dict[str, list[str]])` with `access_for(path: str) -> list[str]`; `apply_private(conn, rules) -> ApplyResult(revision: int, purged: int)`; `apply_company(conn, company) -> ApplyResult`; `load_private(conn, lock=False) -> tuple[PrivateRules, int] | None`; `load_company(conn, lock=False) -> tuple[Company, int] | None`; `purge_documents(conn, ids: list[UUID]) -> None`; `queue_projection(conn, ids: list[UUID]) -> None`

```yaml
# config/company.yaml.example
users:
  ana:   {email: ana@example.com,   groups: [everyone, finance]}
  bruno: {email: bruno@example.com, groups: [everyone]}
connections:
  files:
    - name: sample
      root: ../sample            # relative to this file
      access:                    # folders relative to root; most specific wins
        .: [everyone]
        finance: [finance]
```

**Acceptance tests** (`tests/acceptance/test_task_03.py`):

| ID | Must be true | From the design |
|----|--------------|-----------------|
| AT-3.1 | Marking an indexed document private removes its text, title and path from Postgres in one step | Marking later |
| AT-3.2 | Rejected private rules leave the stored rules unchanged | Invalid rules file |
| AT-3.3 | A file in an unmapped folder is visible to nobody; the most specific mapping wins | Filesystem |
| AT-3.4 | Removing a user from a group is stored immediately, with no document re-read | Identity and permissions |

- [ ] **Step 0: Write and lock the acceptance tests**, following the acceptance loop

- [ ] **Step 1: Write the failing unit tests**

```python
def test_most_specific_folder_wins(sample):
    c = sample.connections[0]
    assert c.access_for(f"{c.root}/a.md") == ["group:everyone"]
    assert c.access_for(f"{c.root}/Finance/deep/b.md") == ["group:finance"]
    assert c.access_for(f"{c.root}/finance-tips/b.md") == ["group:everyone"]


def test_unmapped_folder_is_visible_to_nobody(only_finance_mapped):
    c = only_finance_mapped.connections[0]
    assert c.access_for(f"{c.root}/a.md") == []
```

Also `ConfigError` for: unknown keys, duplicate connection names, overlapping roots, access naming a group no user has, an access folder outside its root, and a root that doesn't exist.

- [ ] **Step 2: Write the failing integration tests**

```python
def test_private_apply_purges_in_the_same_transaction(conn, indexed_doc):  # /c/hr/a.md
    result = apply_private(conn, rules("/c/hr"))
    row = get_document(conn, indexed_doc)
    assert result.purged == 1
    assert (row["state"], row["source_id"], row["title"], row["link"], row["access"]) == (
        "purged",
        None,
        None,
        None,
        [],
    )
    assert count_chunks(conn, indexed_doc) == 0
    assert queued(conn, "project") == [indexed_doc] and queued(conn, "ingest") == []


def test_company_apply_changes_access_without_reingesting(conn, indexed_doc):
    ...
    # folder moves from everyone to finance: access == ["group:finance"], version + 1,
    # a project job is queued, no ingest job is queued


def test_removed_connection_is_purged(conn, indexed_doc):
    ...
    # state == "purged", and its connections row is gone
```

- [ ] **Step 3: Run both; expect FAIL**
- [ ] **Step 4: Implement.** Each apply is one transaction that locks its config row `for update`, raises `revision`, and updates documents. `purge_documents` deletes chunks and queued ingest jobs, clears the nullable columns and `access`, sets `purged`, raises `version` and queues projection. `apply_company` replaces users and memberships.
- [ ] **Accept: run `scripts/accept 3`; repeat the loop until it exits 0**
- [ ] **Step 5: Run both; expect PASS. Commit: `feat: company config and transactional apply`**

---

### Task 4: Parsing and chunking

**Files:**
- Create: `src/kb/content.py`
- Test: `tests/unit/test_content.py`

**Interfaces:**
- Produces: `parse(filename: str, data: bytes) -> Parsed(title: str, text: str)`; `Skip(Exception)` with `.reason`, one of `unsupported_type`, `too_large`, `not_text`, `empty`; `chunk(text: str, max_chars: int = 1200) -> list[str]`; `MAX_BYTES = 10 * 1024 * 1024`

**Acceptance tests** (`tests/acceptance/test_task_04.py`):

| ID | Must be true | From the design |
|----|--------------|-----------------|
| AT-4.1 | Markdown and text files produce a title and chunks that lose no words | Content processing |
| AT-4.2 | Oversized, binary, empty and unsupported files each give a stated reason | Content processing |

- [ ] **Step 0: Write and lock the acceptance tests**, following the acceptance loop

- [ ] **Step 1: Write the failing tests**

```python
def test_markdown_title_from_first_heading():
    assert parse("x.md", b"intro\n# Leave policy\nText").title == "Leave policy"


def test_title_falls_back_to_filename():
    assert parse("travel notes.txt", b"hello").title == "travel notes"


@pytest.mark.parametrize(
    "name,data,reason",
    [
        ("a.pdf", b"%PDF", "unsupported_type"),
        ("a.txt", b"\xff\xfe\x00bad", "not_text"),
        ("a.txt", b"has\x00nul", "not_text"),
        ("a.md", b"  \n ", "empty"),
        ("a.txt", b"x" * (MAX_BYTES + 1), "too_large"),
    ],
)
def test_skips(name, data, reason):
    with pytest.raises(Skip) as e:
        parse(name, data)
    assert e.value.reason == reason


@given(st.text(max_size=5000))
def test_chunks_lose_nothing_but_whitespace(text):
    chunks = chunk(text)
    assert all(0 < len(c) <= 1200 for c in chunks)
    assert "".join("".join(chunks).split()) == "".join(text.split())
```

Also: a UTF-8 byte-order mark is stripped, and two 700-character paragraphs give two chunks split at the paragraph break.

- [ ] **Step 2: Run; expect FAIL**
- [ ] **Step 3: Implement.** Supported: `.md`, `.markdown`, `.txt`, UTF-8 only. Pack whole paragraphs up to the limit; split a longer paragraph at whitespace, or mid-word if it has none.
- [ ] **Accept: run `scripts/accept 4`; repeat the loop until it exits 0**
- [ ] **Step 4: Run; expect PASS. Commit: `feat: parse and chunk text files`**

---

### Task 5: Connector interface and filesystem connector

**Files:**
- Create: `src/kb/connectors/__init__.py`, `src/kb/connectors/base.py`, `src/kb/connectors/filesystem.py`
- Test: `tests/unit/connector_contract.py`, `tests/unit/test_filesystem.py`, `tests/unit/test_memory_connector.py`

**Interfaces:**
- Consumes: `FileConnection`, `PrivateRules`, `is_builtin_excluded`, `MAX_BYTES`
- Produces:

```python
@dataclass(frozen=True)
class Item:
    source_id: str; filename: str; link: str
    modified_at: datetime; fingerprint: str; access: list[str]

@dataclass(frozen=True)
class Listing:
    items: list[Item]
    unreadable: list[str]      # source_id prefixes whose contents are unknown
    private_count: int         # a count only, never names

class Connector(Protocol):
    name: str
    def list_items(self) -> Listing: ...
    def fetch(self, source_id: str) -> bytes: ...

class RetryLater(Exception): ...
class ReconnectNeeded(Exception): ...
class ItemUnreadable(Exception): ...
class ItemGone(Exception): ...
class ItemPrivate(Exception): ...

FilesystemConnector(connection: FileConnection, rules: PrivateRules)
```

**Acceptance tests** (`tests/acceptance/test_task_05.py`):

| ID | Must be true | From the design |
|----|--------------|-----------------|
| AT-5.1 | A private file is never opened | Checked before reading |
| AT-5.2 | An unavailable root is an error, never an empty listing | Filesystem |
| AT-5.3 | Symlinks can't expose a private file | Aliases |
| AT-5.4 | A second, unrelated connector passes the same contract | Goal 5 |

- [ ] **Step 0: Write and lock the acceptance tests**, following the acceptance loop

- [ ] **Step 1: Write the contract as a reusable base class.** Subclasses provide `make(files: dict[str, bytes], private: list[str])`. Assertions: listing twice gives equal results; every listed item can be fetched; private items are absent from `items` and counted; fetching a private item raises `ItemPrivate`; fetching a missing item raises `ItemGone`; changed content changes the fingerprint; every item has an access list. Run it for the filesystem and for a dictionary-backed connector defined in `test_memory_connector.py`.

- [ ] **Step 2: Write the filesystem-specific failing tests**

```python
def test_private_file_is_never_opened(tree, monkeypatch):
    opened = spy_on_os_open(monkeypatch)
    c = tree.connector(private=["**/hr"])
    c.list_items()
    with pytest.raises(ItemPrivate):
        c.fetch(tree.path("hr/pay.md"))
    assert not any("hr/pay.md" in str(p) for p in opened)


def test_missing_root_is_an_error_not_an_empty_folder(tree):
    shutil.rmtree(tree.root)
    with pytest.raises(RetryLater):
        tree.connector().list_items()


def test_unreadable_subfolder_is_reported(tree):
    tree.path_obj("locked").chmod(0)
    listing = tree.connector().list_items()
    assert listing.unreadable == [tree.path("locked")]
    assert tree.path("a.md") in ids(listing)
```

Also: symlinks to files and folders are neither listed nor fetched, including a file swapped for a symlink after listing; built-in exclusions are absent; sockets and pipes are ignored.

- [ ] **Step 3: Run `uv run pytest tests/unit -v`; expect FAIL**
- [ ] **Step 4: Implement.** `source_id` is the real path, NFC. `link` is the `file://` URI. `fingerprint` is `f"{size}:{mtime_ns}:{ctime_ns}"`, so scans never read content. `fetch` checks the rules, confirms `realpath` is unchanged and inside the root, opens with `O_RDONLY | O_NOFOLLOW | O_NONBLOCK`, confirms a regular file, and reads at most `MAX_BYTES + 1`.
- [ ] **Accept: run `scripts/accept 5`; repeat the loop until it exits 0**
- [ ] **Step 5: Run; expect PASS. Commit: `feat: connector interface and filesystem connector`**

---

### Task 6: Sync, jobs and ingestion

**Files:**
- Create: `src/kb/sync.py`, `src/kb/jobs.py`, `src/kb/ingest.py`
- Test: `tests/integration/test_sync.py`, `tests/integration/test_jobs.py`, `tests/integration/test_ingest.py`

**Interfaces:**
- Consumes: Tasks 1 to 5
- Produces: `scan(conn, connection_name: str) -> ScanResult(status: str, added: int, changed: int, removed: int)`; `enqueue(conn, kind: str, document_id: UUID) -> None`; `claim(conn, kind: str) -> Job | None`; `finish(conn, job) -> None`; `retry(conn, job, reason: str) -> None`; `requeue_running(conn) -> int`; `ingest(conn, job) -> None`

**Acceptance tests** (`tests/acceptance/test_task_06.py`):

| ID | Must be true | From the design |
|----|--------------|-----------------|
| AT-6.1 | Nothing is indexed until private rules have been applied | Invalid rules file |
| AT-6.2 | A file marked private while being read is never stored | Checked before reading |
| AT-6.3 | Work left unfinished by a dead worker completes, giving the same documents as a clean sync | Goal 2 |
| AT-6.4 | One bad file doesn't stop the others | Sync |
| AT-6.5 | An unmounted folder doesn't purge documents | Filesystem |

- [ ] **Step 0: Write and lock the acceptance tests**, following the acceptance loop

- [ ] **Step 1: Write the failing tests**

| Test | Assertions |
|------|-----------|
| `test_nothing_is_indexed_before_private_rules_are_applied` | status `error`, detail `private_rules_not_applied`, no documents |
| `test_new_file_is_pending_then_indexed` | after scan: `pending` and one ingest job; after ingest: `indexed`, chunks stored, project job queued |
| `test_unchanged_file_queues_nothing` | second scan: no added, changed or removed |
| `test_changed_file_stays_searchable_until_reingested` | after the second scan, state is still `indexed` and one ingest job is queued |
| `test_deleted_file_is_purged` | `purged`, no chunks, project job queued |
| `test_deleted_then_restored_file_returns` | same ID, higher version, `indexed` |
| `test_unreadable_subfolder_keeps_its_documents` | documents still `indexed`, connection status `warning` |
| `test_missing_root_keeps_everything` | documents unchanged, connection status `error` |
| `test_rules_changed_during_scan` | rules applied between listing and storing: the scan stores nothing, returns status `superseded` |
| `test_marked_private_during_ingest` | rules applied between fetch and store: no chunks stored, state `purged` |
| `test_file_deleted_before_ingest` | no exception, job finished, next scan purges it |
| `test_bad_file_does_not_block_others` | bad file `skipped` with reason `not_text`; good file `indexed` |
| `test_retry_schedule` | delays 5, 30, 120, 600 seconds; the fifth ingest failure sets job and document `failed` |
| `test_failed_update_keeps_the_old_version_searchable` | an already indexed document stays `indexed`; the job is `failed` |
| `test_projection_never_gives_up` | after 20 failures it is still `queued`, with a delay of at most 60 seconds |
| `test_requeue_running` | a job left `running` by a dead worker becomes `queued` |

- [ ] **Step 2: Run; expect FAIL**

- [ ] **Step 3: Implement `scan`**

List outside any transaction, remembering both config revisions. Then, in one transaction, take both config rows `for share`; if either revision changed, return `superseded`. Otherwise apply additions, changes, access changes and removals. Never remove a document at or beneath an `unreadable` prefix.

- [ ] **Step 4: Implement `jobs`.** Claim with `for update skip locked` and commit the claim before working. If a new job of the same kind was queued while this one ran, `retry` deletes the running job rather than breaking the unique index; `requeue_running` does the same.

- [ ] **Step 5: Implement `ingest`**

Remember the document's version, then fetch, parse and chunk outside any transaction. Then, in one transaction, take the private config row `for share` and the document row `for update`. If the version changed, discard the work and queue ingest again unless the document is `purged`. If the path is now private, purge it. Otherwise replace the chunks, set title and state, raise the version and queue projection.

Reasons are fixed codes (`not_text`, `item_unreadable`, `internal_error`), never exception text, which can contain paths.

- [ ] **Accept: run `scripts/accept 6`; repeat the loop until it exits 0**
- [ ] **Step 6: Run; expect PASS. Commit: `feat: sync, job queue and ingestion`**

---

### Task 7: Projection into OpenSearch

**Files:**
- Create: `src/kb/projection.py`
- Test: `tests/integration/test_projection.py`

**Interfaces:**
- Consumes: Task 6 jobs and the data model
- Produces: `create_index(os_client, name: str) -> None` (no-op if present); `project(conn, os_client, index: str, job) -> None`; `rebuild(conn, os_client, index: str) -> int` (documents queued); `index_contents(os_client, index: str) -> set[tuple[str, int, str, tuple[str, ...]]]` for tests (document ID, ordinal, text, sorted access)

**Acceptance tests** (`tests/acceptance/test_task_07.py`):

| ID | Must be true | From the design |
|----|--------------|-----------------|
| AT-7.1 | OpenSearch can be deleted and rebuilt from Postgres with identical contents | Architecture |
| AT-7.2 | A delayed job can't bring back a purged document | Sync |
| AT-7.3 | After a purge, the document's text is gone from the index | Goal 6 |

- [ ] **Step 0: Write and lock the acceptance tests**, following the acceptance loop

- [ ] **Step 1: Write the failing tests**

| Test | Assertions |
|------|-----------|
| `test_index_matches_postgres` | after projecting, `index_contents` equals the same query against Postgres |
| `test_shorter_document_leaves_no_old_chunks` | five chunks become two; two remain |
| `test_purged_document_leaves_nothing` | its unique word is found nowhere in the index |
| `test_projecting_twice_changes_nothing` | equal `index_contents` |
| `test_late_job_cannot_resurrect_a_purged_document` | index, purge, project, then run an old project job: still absent |
| `test_access_change_is_projected` | new access on every chunk |
| `test_accent_folding` | `zazolc` and `ZAŻÓŁĆ` both match text containing `zażółć` |
| `test_rebuild_from_postgres` | delete the index, rebuild, run the jobs: same contents |

- [ ] **Step 2: Run; expect FAIL**

- [ ] **Step 3: Implement**

One OpenSearch document per chunk, with ID `{document_id}:{ordinal}` and fields `document_id` (keyword), `ordinal`, `doc_version` (long), `access` (keyword), `title` and `text`. Mapping is `dynamic: strict`; one shard, no replicas. Text analyser: `standard` tokenizer, then `lowercase` and `asciifolding`.

`project` locks the document row, reads current state, and holds the lock through the OpenSearch write, so jobs for one document can't interleave:
- `indexed`: bulk write with `version_type: external_gte` and the document's version; refresh; delete chunks of this document with a lower `doc_version`.
- anything else: refresh, then delete all its chunks.

Check the bulk response for per-item errors and raise if there are any; bulk calls don't raise by themselves.

- [ ] **Accept: run `scripts/accept 7`; repeat the loop until it exits 0**
- [ ] **Step 4: Run; expect PASS. Commit: `feat: project documents into OpenSearch`**

---

### Task 8: Permission-checked search

**Files:**
- Create: `src/kb/search.py`
- Test: `tests/integration/test_search.py`, `tests/integration/test_no_leaks.py`

**Interfaces:**
- Consumes: `load_private`, the index from Task 7
- Produces: `search(conn, os_client, index: str, user_id: str, query: str, limit: int = 10) -> list[Result]`; `Result(document_id: str, title: str, link: str, snippet: str, connection: str)`; `UnknownUser(Exception)`; `InvalidQuery(Exception)`; `MAX_QUERY = 500`; `MAX_LIMIT = 50`

**Acceptance tests** (`tests/acceptance/test_task_08.py`):

| ID | Must be true | From the design |
|----|--------------|-----------------|
| AT-8.1 | Access revoked in Postgres takes effect on the next search, even with a stale index | Goal 1 |
| AT-8.2 | A private document is hidden on the next search, even before its purge | Goal 6 |
| AT-8.3 | No user in a randomly generated company ever sees a document they shouldn't | Goal 1 |
| AT-8.4 | Every search leaves an audit record without document content | Goal 3 |

- [ ] **Step 0: Write and lock the acceptance tests**, following the acceptance loop

- [ ] **Step 1: Write the failing search tests**

```python
def test_revoked_in_postgres_but_stale_in_opensearch(world):
    world.index("a.md", "budget", access=["group:finance"])
    assert titles(world.search("ana", "budget")) == ["a"]
    world.sql("delete from memberships where user_id='ana' and group_id='finance'")
    assert world.search("ana", "budget") == []


def test_private_rule_applies_even_if_nothing_was_purged(world):
    world.index("a.md", "budget", access=["group:everyone"])
    world.store_private_rules_only("**/a.md")  # writes config, skips the purge
    assert world.search("ana", "budget") == []


def test_dropped_results_are_replaced(world):
    # 60 matches rank first but were revoked in Postgres only; 5 permitted ones rank below
    assert len(world.search("ana", "budget", limit=5)) == 5


def test_text_comes_from_postgres_not_the_index(world):
    # chunk replaced in Postgres, index still holds the old text
    assert "old secret" not in world.search("ana", "budget")[0].snippet
```

Also:
- One result per document, even if several chunks match.
- A title match ranks above a body match.
- Unknown user raises `UnknownUser`; blank, over 500 characters, or a limit outside 1 to 50 raises `InvalidQuery`.
- `'"'`, `'*'`, `'AND ('`, `'title:x'` and an emoji return a list without error.
- One audit row per search, with user, query, returned IDs and dropped count.
- With no private rules stored, search returns nothing.

- [ ] **Step 2: Write the failing leak test.** For seeds 0 to 4, generate 8 users, 5 groups and 40 documents that all contain `common`, with random access, private rules and states. Then change random memberships, access lists and rules in Postgres **without** projecting. For every user, the returned IDs must equal those from a plain Python reference that reads the original data structures and shares no code with `search.py`, intersected with the documents the stale index would offer. Nothing outside the reference may ever be returned.

- [ ] **Step 3: Run; expect FAIL**

- [ ] **Step 4: Implement**

1. Load the user's principals: `user:{id}` plus `group:{g}` for each membership.
2. Query with `multi_match` on `title^2` and `text`, a `terms` filter on `access` inside the `bool` query, and `collapse` on `document_id`. Fetch pages of 50 using `from`, at most 10 pages.
3. For each page, use one `repeatable read` transaction that **reloads** principals and private rules and reads the documents and matched chunks. Keep a document only if its state is `indexed`, its access overlaps the principals, its path isn't private and the chunk still exists.
4. Stop when `limit` is reached or matches run out.
5. Build the snippet from the Postgres chunk: 240 characters around the first query word, or the start.
6. Write the audit row. If that fails, the search fails.

- [ ] **Accept: run `scripts/accept 8`; repeat the loop until it exits 0**
- [ ] **Step 5: Run; expect PASS. Commit: `feat: permission-checked keyword search`**

---

### Task 9: Tokens and HTTP API

**Files:**
- Create: `src/kb/tokens.py`, `src/kb/api.py`
- Test: `tests/unit/test_tokens.py`, `tests/integration/test_api.py`

**Interfaces:**
- Consumes: `search`, `Settings`
- Produces: `issue(secret: str, user_id: str, hours: int = 12) -> str`; `verify(secret: str, token: str) -> str` (raises `InvalidToken`); `create_app(settings) -> FastAPI`

| Route | Auth | Response |
|-------|------|----------|
| `POST /search` `{"query": str, "limit": int = 10}` | Bearer | `{"results": [Result]}` |
| `GET /connections` | Bearer | `{"connections": [{name, status, detail, last_success_at}]}` |
| `GET /health` | none | `{"postgres": bool, "opensearch": bool}`; 200, or 503 if either is false |

**Acceptance tests** (`tests/acceptance/test_task_09.py`):

| ID | Must be true | From the design |
|----|--------------|-----------------|
| AT-9.1 | The user can't be chosen by request content | Identity and permissions |
| AT-9.2 | With Postgres down, search returns an error and no results | Search |
| AT-9.3 | Logs contain no titles, paths, text or queries | Private data |

- [ ] **Step 0: Write and lock the acceptance tests**, following the acceptance loop

- [ ] **Step 1: Write the failing tests**
  - Tokens: round trip; expired, altered, wrong secret, `alg: none` and missing `sub` are all rejected.
  - API: 401 with no token, a bad token, or a user since removed; 422 for each invalid query; an extra `user_id` field in the body gives 422; ana finds a finance document and bruno gets an empty list.
  - Outages: with either service unreachable, `/search` gives 503 and `{"detail": "search_unavailable"}`, with no results.
  - Logs captured during a search contain neither the query, title nor path.
- [ ] **Step 2: Run; expect FAIL**
- [ ] **Step 3: Implement.** HS256 with `algorithms=["HS256"]` and required `sub` and `exp`. Request models forbid extra fields.
- [ ] **Accept: run `scripts/accept 9`; repeat the loop until it exits 0**
- [ ] **Step 4: Run; expect PASS. Commit: `feat: search API with signed tokens`**

---

### Task 10: Worker, CLI and sample walkthrough

**Files:**
- Create: `src/kb/worker.py`, `src/kb/cli.py`, `sample/` (about 8 short files), `README.md`
- Test: `tests/integration/test_worker.py`, `tests/integration/test_cli.py`, `tests/integration/test_end_to_end.py`

**Interfaces:**
- Consumes: everything above
- Produces: `run_worker(settings, stop: threading.Event, scan_interval: float = 10.0) -> None`, and these commands:

| Command | Does |
|---------|------|
| `kb init` | create tables and index |
| `kb company apply` | validate and store `company.yaml` |
| `kb private apply` | validate and store `private.yaml`; print how many documents were purged and warn about rules matching nothing |
| `kb private preview` | using the files on disk, not the stored rules, list what would be indexed and skipped, without opening any file |
| `kb worker` / `kb api` | run each process; the API listens on `127.0.0.1:8000` |
| `kb token USER` | print a token |
| `kb search QUERY` | call the API using `KB_TOKEN` |
| `kb status` | connections, documents by state, failed jobs by reason |
| `kb index rebuild` | recreate the index and queue every document |

`private apply` finds unmatched rules by walking the connected folders' names only. A rejected file exits with code 1 and prints `Nothing changed: <reason>`.

**Acceptance tests** (`tests/acceptance/test_task_10.py`):

| ID | Must be true | From the design |
|----|--------------|-----------------|
| AT-10.1 | A planted private file's text appears nowhere: database, index, logs or results | Goal 6 |
| AT-10.2 | Ana finds the finance file and bruno doesn't, using only the CLI | Permissions |
| AT-10.3 | Marking a file private hides it immediately and purges it within 2 minutes, during a large import | Goals 1 and 6 |
| AT-10.4 | Moving a file into a private folder removes it | Private files |
| AT-10.5 | Preview lists what would be indexed and skipped, without opening a file | Preview |

- [ ] **Step 0: Write and lock the acceptance tests**, following the acceptance loop

- [ ] **Step 1: Write the failing worker tests**
  - `test_projection_continues_while_ingest_is_stuck`: block one ingest, purge another document, and expect its projection within 5 seconds.
  - `test_second_worker_refuses_to_start`: the second exits with a clear message.
  - `test_leftover_running_job_is_picked_up` after a restart.
  - `test_worker_survives_a_postgres_or_opensearch_outage`: calls fail for a while, then work resumes without a restart.

- [ ] **Step 2: Write the failing CLI tests**
  - An invalid `private.yaml` exits 1, prints `Nothing changed`, and leaves the stored rules as they were.
  - A rule matching nothing prints a warning naming that rule, and is still applied.
  - Preview lists indexed and private files and opens none (reuse the `os.open` spy).

- [ ] **Step 3: Write the failing end-to-end test.** With the real worker and API over a temporary folder:
  1. A planted private file contains `zebra-canary`. After sync, that word is absent from every Postgres table, the index, the logs and every search.
  2. Ana finds the finance file; bruno doesn't.
  3. Marking an indexed file private hides it on the very next search, and its text leaves the index within 10 seconds.
  4. Moving a file into a private folder removes it within 30 seconds.
  5. Editing a file makes its new text searchable within 30 seconds.

- [ ] **Step 4: Run; expect FAIL**

- [ ] **Step 5: Implement.** Three threads, each with its own database connection: scan, project (the fast lane) and ingest (the slow lane). A session-level Postgres advisory lock enforces a single worker; after taking it, call `requeue_running`. Each loop logs an error code and reconnects after a failure.

- [ ] **Step 6: Create the sample files.** Handmade text covering everyone and finance folders, a private `hr/` folder, a near-duplicate pair, an accented filename and one unsupported file.

- [ ] **Step 7: Write `README.md`.** Cover setup, a walkthrough of the commands above as ana and bruno, and this warning: keep your own files, and any results derived from them, outside this folder, because an AI coding assistant working here sends what it reads to its provider.

- [ ] **Step 8: Verify everything**

Run `uv run ruff check . && uv run pytest`. Expected: all pass, none skipped.
Then follow the README from an empty database, exactly as written. Expected: ana finds the finance sample, bruno doesn't, and nobody finds anything from `hr/`.

- [ ] **Accept: run `scripts/accept 10`; repeat the loop until it exits 0**
- [ ] **Step 9: Commit: `feat: worker, CLI and sample walkthrough`**
