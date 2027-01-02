# Company knowledge search

Search for a company's files that respects who may see what. It reads local folders, keeps the text in Postgres and finds it with OpenSearch. Everything runs on your machine: no AI model and no outside service is contacted.

- **Permissions:** people only find files in folders their groups may see. A folder nobody is given is visible to nobody.
- **Private files:** you list files and folders that must never be read or shown. Private always wins.
- **Languages:** documents and searches work in English and Polish, with or without accents. Other forms of a word match too: `invoice` finds `invoices`, and `umowa` finds `umowy` and `umowie`. The exact word counts more. For other Polish forms, type the accents: `umowe` finds `umowę`, but not `umowa`. Names need their capital letter in the same way: `Gdańska` finds `Gdańsk`, but `gdańska` doesn't.
- **Amounts** match with a decimal comma or point: `1234.56` finds `1 234,56`, `1,234.56` and `1234,56zł`.
- **File types:** PDF, Word (`.docx`), Excel (`.xlsx`), Markdown and plain text, up to 10 MB each. Other types are skipped for now, and so are scanned PDFs, because they hold pictures of text.

More steps follow. The [design](docs/superpowers/specs/2026-12-30-knowledge-search-platform-design.md) describes them, and the [backlog](docs/backlog.md) collects later ideas.

> **Keep your own files outside this folder**, and also anything derived from them, such as search results, logs or copies of the database. If you use an AI coding assistant in this project, it sends what it reads here to its provider. The files in `sample/` are invented and safe to share.

## How it works

```mermaid
flowchart LR
    folders[("Your folders")]
    config["Config files"]

    subgraph worker["kb worker"]
        read["Scan and read"]
        update["Update index"]
    end

    postgres[("Postgres")]
    opensearch[("OpenSearch")]

    subgraph api["kb api"]
        search["Search"]
    end

    person(["Person"])

    folders --> read --> postgres
    config -->|apply| postgres
    postgres --> update --> opensearch
    opensearch -->|1 candidates| search
    postgres -->|2 final check| search
    search <-->|token| person
```

- **The worker scans your folders** and stores each file's text and permissions in Postgres. It checks the private rules before opening a file, and again before storing its text.
- **Postgres is the truth.** It also holds the applied config, the list of waiting work and a record of searches.
- **OpenSearch is a copy** that makes searching fast. It can be rebuilt from Postgres at any time.
- **Every search has two steps.** OpenSearch suggests candidates, then Postgres decides which of them this person may see right now and supplies their text. An outdated index can't reveal anything.
- **The token says who is searching.** Nothing else in a request can change that.

Everything listens only on your machine.

## Lifecycle of a document

```mermaid
stateDiagram-v2
    direction LR
    [*] --> pending: found by a scan
    pending --> indexed: text stored
    pending --> skipped: can't be indexed
    pending --> failed: can't be read
    skipped --> indexed: edited
    failed --> indexed: edited
    indexed --> indexed: edited
    indexed --> purged: deleted or private
    purged --> pending: back again
```

These are the states that `kb status` counts. A document in any state becomes `purged` when its file is deleted or made private.

1. **Found.** Every 10 seconds the worker lists your folders, without opening any file. Files that match a private rule are left out at this point. A new file is stored as `pending`, with its path and the groups that may see it.
2. **Read.** The worker checks the private rules again, opens the file and splits its text into passages of up to 1,200 characters. It checks the rules once more before storing them. The document is now `indexed`. A file that can't be used, for example because it is a scanned PDF or needs a password, is `skipped`; one of an unsupported type isn't even opened. One that can't be read after several attempts is `failed`.
3. **Made searchable.** The passages are copied to the search index, usually within seconds.
4. **Searched.** The index suggests matches. Postgres then checks that the document still exists, isn't private and may be seen by this person, and supplies the text that is shown.
5. **Edited.** The next scan notices the change and the file is read again. Until then, search finds the earlier version.
6. **Given other permissions.** After `kb company apply`, the new groups count from the next search. The file isn't read again.
7. **Removed.** When a file is deleted, moved away or marked private, its text, title and path are deleted from Postgres, and then from the index. Only an ID without content is left, as `purged`, so that delayed work can't bring it back. After `kb private apply` the file is gone from the next search; a deleted file follows at the next scan.
8. **Back again.** If the file returns or is no longer private, it starts again at step 1.

If a folder can't be reached, for example because a disk is unplugged, its documents stay as they are.

## Setup

It has only been tried on macOS so far. You need [Docker](https://docs.docker.com/get-docker/) and [uv](https://docs.astral.sh/uv/). Run every command from this folder.

1. Create your settings and config files. Git ignores all three copies.

   ```sh
   cp .env.example .env
   cp config/company.yaml.example config/company.yaml
   cp config/private.yaml.example config/private.yaml
   ```

2. Generate a secret and paste it after `KB_TOKEN_SECRET=` in `.env`. It signs the tokens that say who is searching.

   ```sh
   uv run python -c "import secrets; print(secrets.token_urlsafe(48))"
   ```

3. Start Postgres and OpenSearch.

   ```sh
   docker compose up -d --wait
   ```

   If port 5432 or 9200 is taken, change `KB_PG_PORT` or `KB_OS_PORT` in `.env`, and the same port in the address below it.

4. Load the settings. The commands don't read `.env` themselves, so do this **in every terminal** you use.

   ```sh
   set -a; . ./.env; set +a
   ```

5. Create the tables and the search index.

   ```sh
   uv run kb init
   ```

## Walkthrough with the sample files

`config/company.yaml` has two invented users. Ana is in the groups `everyone` and `finance`; Bruno is only in `everyone`. Everyone may see `sample/`, except `sample/finance`, which is for the finance group. `config/private.yaml` makes the `hr` folder private.

**1. Apply the company config, and check what would be indexed.** The preview lists file names and opens no file.

```sh
uv run kb company apply
uv run kb private preview
```

The six files that would be indexed come first, then the private one from `hr/`, then a table of lunch prices, whose type isn't supported.

**2. Apply the private rules.** Nothing is indexed until you have done this once, even if the list is empty.

```sh
uv run kb private apply
```

**3. Start the worker**, which reads the files. It keeps running and looks for changes every 10 seconds. Stop it with Ctrl-C.

```sh
uv run kb worker
```

**4. Start the API in a second terminal**, after loading the settings there. It listens only on this machine.

```sh
set -a; . ./.env; set +a
uv run kb api
```

**5. In a third terminal, search as Ana.** Load the settings there too.

```sh
set -a; . ./.env; set +a
uv run kb status
export KB_TOKEN=$(uv run kb token ana)
uv run kb search marmalade
```

Once `status` shows `indexed: 6`, Ana finds the budget. Results can take a few more seconds to appear. The order of results means little with so few files.

Polish works with and without accents, and in any form of a word. All of these find the Polish Wi-Fi guide:

```sh
uv run kb search hasło
uv run kb search haslo
uv run kb search hasłem
```

**6. Search as Bruno.** He finds the travel policies but not the budget.

```sh
export KB_TOKEN=$(uv run kb token bruno)
uv run kb search reimbursement
uv run kb search marmalade
```

**7. Nobody finds the private file.** Its text includes the word `croissant`, and this prints `No results.` for Bruno and for Ana:

```sh
uv run kb search croissant
```

## Adding your own folders

1. Add a connection to `config/company.yaml`, lined up with the one that is there. This one shows everything in the folder to the finance group:

   ```yaml
       - name: invoices
         root: /path/to/invoices    # or relative to this file
         access:
           .: [finance]             # a folder nobody is given is visible to nobody
   ```

   Groups come from `users` in the same file. Folders listed under `access` are relative to `root`, and the most specific one wins. Two connections can't overlap.

2. List what must stay private in `config/private.yaml`.

3. Check the preview before you apply anything. A running worker picks up the change at its next scan.

   ```sh
   uv run kb private preview
   uv run kb private apply
   uv run kb company apply
   ```

Removing a connection and applying again removes its documents from search. Your files are never changed.

## Commands

| Command | What it does |
|---------|--------------|
| `uv run kb init` | Creates the tables and the search index. Harmless to repeat. |
| `uv run kb company apply` | Checks `company.yaml` and puts it into effect. |
| `uv run kb private preview` | Lists what would be indexed and skipped, using the files on disk. Opens no file. |
| `uv run kb private apply` | Checks `private.yaml` and puts it into effect. |
| `uv run kb worker` | Scans folders and keeps the index up to date. Only one can run. |
| `uv run kb api` | Serves searches on `127.0.0.1`, port 8000 unless you set `KB_API_PORT`. |
| `uv run kb token USER` | Prints a token for a user. It works for 12 hours. |
| `uv run kb search QUERY` | Searches as the user whose token is in `KB_TOKEN`. Put several words in quotes. |
| `uv run kb status` | Shows connections, documents and failures. |
| `uv run kb index rebuild` | Empties the search index and fills it again. |
| `uv run kb eval [FOLDER]` | Scores search with fixed questions. See [Measuring search quality](#measuring-search-quality). |

Editing a config file changes nothing until you apply it. If a file has a mistake, `apply` prints `Nothing changed:` with the reason, and the earlier version stays in effect.

Under `access` in `company.yaml`, name real folders, not links to them: `kb company apply` refuses a link. If you later replace a folder named there with a link, name the real folder instead and run `kb company apply` again. Until then, its files can be visible to the groups of the folder above it.

## Private files

`config/private.yaml.example` explains how to write the rules.

- **Marking a file private** and running `kb private apply` removes it from search at once. The running worker then removes its text from the index, usually within seconds.
- **This is not secure deletion.** Traces of the text can stay in the database files of Postgres and OpenSearch until their routine cleanup. Earlier searches also stay in the audit record, with the words that were typed.
- **Heed the warnings.** `kb private apply` names every rule that matches no file, which often means a typing mistake. A rule for a hidden file or a key file is named too, because those are always excluded and never listed.
- **Links:** links to files and folders are never followed while indexing. If a rule names a link, its target is private as well, but the target is looked up only when you apply the rules. Run `kb private apply` again after creating or changing a link that a rule names.
- **Copies** of a private file elsewhere are not recognised.

## What `kb status` means

**Connections** are the folders in `company.yaml`, as of their latest scan:

- `ok`: the folder was read completely.
- `warning`: some subfolders or files couldn't be read. What was indexed from them before is kept.
- `error`: the folder couldn't be read, or no private rules were ever applied. Nothing is removed from the index because of it.

**Documents** are counted by state:

- `pending`: found, not read yet.
- `indexed`: read. It can be searched a moment later.
- `skipped`: an unsupported type, too large, empty, not text, a PDF without text such as a scan, protected with a password, or damaged.
- `failed`: couldn't be read after several attempts.
- `purged`: removed or private. Only an ID without a name or text is left.

**Failed jobs** are counted by reason. Editing or touching a failed file (`touch FILE`) makes the worker try it again. So does a change in the connection's status, for example when a missing disk comes back.

`kb status` doesn't show updates that keep failing to reach the search index. If a file is `indexed` but search doesn't find it, look for `project_error` in the worker's output.

## When something goes wrong

The worker survives an outage of Postgres or OpenSearch and carries on afterwards. Its output has document IDs and reason codes, never names or text. Two limits for now:

- It exits if Postgres or OpenSearch is down when it first starts. Start them, then start it again.
- If reading a file hangs, for example on a network disk that went away, new files stay `pending`, and the worker may stop working without a message. Restart it.

More failure handling is in the [backlog](docs/backlog.md).

Rebuild the index after any of these, with the worker running:

- OpenSearch hung for a while, or the worker was killed. Removed text can then be left in the index. Search still hides it, and the rebuild deletes it.
- Postgres was restored from a backup.

```sh
uv run kb index rebuild
```

Search finds little until the worker has gone through all documents. If the command reports a failure, run it again.

## Updating an existing setup

Stop the worker and the API and update the code. Then let Docker apply the current settings of both services. Do this before starting the worker, because OpenSearch needs the Polish dictionary that comes with the code. Without it, the worker stops and says so, and the old index stays:

```sh
docker compose up -d --wait
```

Early versions let OpenSearch keep the text of searches in indexes named `top_queries-*`. This is turned off now, but old ones stay until you delete them (change the port if you use another):

```sh
curl -X DELETE "http://127.0.0.1:9200/top_queries-*"
```

Then run `uv run kb init` and `uv run kb company apply`, and start the worker and the API again.

The rest happens by itself. If the update changes the search index, the worker builds it again when it starts and logs `index_rebuilt`. Search fails or finds little until the worker has gone through all documents.

If the update changes how files are read, the worker reads every file once more. Files that were skipped because their type wasn't supported are then read too. Until a file's turn comes, search finds its earlier text. New and edited files wait their turn meanwhile, so with many files they can take longer than usual to appear.

## Measuring search quality

`kb eval` asks fixed questions about a fixed collection of documents, scores the results and compares them with a saved baseline. It fails if search got worse in English or Polish, or if anyone was shown a document they must not see. Load the settings first, as for every command.

```sh
scripts/fetch-handbook   # once; downloads public handbook pages from gitlab.com
uv run kb eval
```

It uses a database and an index of its own, so your files and your index stay untouched. [Evaluation](docs/evaluation.md) explains the scores and shows today's.

### With your own files

Make a folder **outside this project**, for example `~/my-eval`. Its name may only have `a-z`, `0-9`, `-` and `_`, and no other evaluated folder should have the same name. It holds:

- `company.yaml` and `private.yaml`, as in `config/`. A relative `root` starts at this folder. Your documents can be in it or elsewhere.
- `questions.yaml`, with the questions and the documents that answer them:

  ```yaml
  - id: notice-period
    language: en                      # en or pl
    user: ana                         # a user of company.yaml
    question: how long is the notice period
    relevant: [docs/contract.pdf]     # paths starting at this folder; ../ works too
    forbidden: []                     # documents that this user must not be shown
    kind: paraphrase                  # exact, forms, paraphrase, cross-language, near-duplicate, stale or none
    split: tune                       # tune for trying changes out, check for confirming them
  ```

- `baseline.json`, which `--save` writes.

```sh
uv run kb eval ~/my-eval --save   # the first time
uv run kb eval ~/my-eval          # after a change
```

The report shows question IDs and can show paths, but no text, and no questions except in an error message about a file. Keep it outside the project as well.

The text of these files and your questions are stored in the evaluation's own database and index until you delete them. For the folder `my-eval` (change the port if you use another):

```sh
docker compose exec postgres dropdb -U kb kb_eval_my-eval
curl -X DELETE "http://127.0.0.1:9200/kb-eval-my-eval"
```

## Development

```sh
uv run pytest              # needs both services running; uses its own test database and index
uv run ruff check .
git fetch --tags --force   # scripts/accept compares the acceptance tests with their tags
scripts/accept 14          # runs the acceptance tests of tasks 1 to 14
```

`--force` is needed because one acceptance test was corrected and its tag replaced. Without it, git keeps the old tag and `scripts/accept` reports a difference.

The code is in `src/kb`, in modules that depend on each other in one direction only, which a test checks:

| Module | What it does | May use |
|--------|--------------|---------|
| `storage/` | The Postgres tables, connections and job queue | |
| `access/` | The company config and the private rules | `storage` |
| `connectors/` | Sources of files; only local folders so far | `access`, `storage` |
| `ingest/` | Compares folders with the database, reads files and stores their text | `connectors`, `access`, `storage` |
| `search/` | Keeps the search index up to date and answers queries | `access`, `storage` |
| `api/` | The HTTP API and its tokens | `search`, `access`, `storage` |

All of them may use `settings.py`. `worker.py`, `evaluation.py` and `cli.py` put everything together.

Use only `sample/` and generated files while developing, never your own.
