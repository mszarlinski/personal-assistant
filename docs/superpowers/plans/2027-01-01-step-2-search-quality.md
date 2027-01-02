# Step 2: Search Quality Implementation Plan

> **For agentic workers:** REQUIRED SUB-SKILL: Use superpowers:subagent-driven-development (recommended) or superpowers:executing-plans to implement this plan task-by-task. Steps use checkbox (`- [ ]`) syntax for tracking.

**Goal:** Find the right document in English and Polish, by word or by meaning, in PDF and Office files too, and prove each improvement with a score.

**Architecture:** A `kb eval` command scores search against fixed questions, so every change is measured. Keyword search gains word forms from a Polish dictionary and an English stemmer. A local embedding model, in a container with no internet route, adds search by meaning; its results are fused with keyword results, and every candidate still passes the same Postgres check.

**Tech Stack:** As step 1, plus pypdf, python-docx, openpyxl, OpenSearch's built-in hunspell filter and k-NN, and llama.cpp serving EmbeddingGemma 2.

**Spec:** `docs/superpowers/specs/2026-12-30-knowledge-search-platform-design.md` (build order, step 2)

## Two pull requests

| Pull request | Tasks | What you get |
|---|---|---|
| **2A: Read more, measure, match word forms** | 11–14 | PDF, Word and Excel; `kb eval`; `faktura` finds `faktury` |
| **2B: Search by meaning** | 15–18 | `wifi password` finds the Polish Wi-Fi guide |

Task numbers continue from step 1, so `scripts/accept N` and the `accept-NN` tags keep working.

## What was measured first

Throwaway tests on the target machine decided these points:

| Question | Result | Decision |
|---|---|---|
| Polish word forms | OpenSearch's Polish plugin gives `umowa` four different stems and turns `invoice` into `invosta`. The LibreOffice Polish dictionary groups every tested form correctly and leaves English alone, using 11 MB | Dictionary, through the built-in hunspell filter. No plugin, no custom image |
| Embedding runtime | The common Python runtime has no build for Intel Macs | llama.cpp in a container; it can also serve the chat model in step 3 |
| Model | EmbeddingGemma 2 (Apache 2.0, 310 MB): 10 of 10 English/Polish test questions, 1.6 chunks a second, 46 ms a question, 485 MB of memory. A multilingual-e5-small conversion: 11 times faster, 2 of 10 | EmbeddingGemma 2. Embedding runs after a file is already searchable by words |
| No internet route | Docker ignores published ports on an internal network. With a small relay container in between, the model answers and can't reach outside | Model on an internal network, relay published on `127.0.0.1` |

## Global Constraints

All of step 1's constraints still apply. In addition:

- No text or question leaves the machine. The model address must be a loopback address; anything else is a settings error.
- Search by meaning returns only candidates. They pass the same access filter and the same Postgres check as keyword results.
- Without `KB_MODEL_URL`, everything works as in step 1. All step 1 acceptance tests run that way.
- If the model is down, search uses keywords only and says so.
- Embeddings are content: purging a document removes them from both stores.
- No tuning by feel: a ranking change needs a `kb eval` result in the pull request.
- Corpus pages from the GitLab handbook are downloaded at commit `600cc7ed1631eb38f44a48a441d3ab2c19f9535c`, never committed. Its licence file is MIT-style.
- Pins: `ghcr.io/ggml-org/llama.cpp@sha256:32ba20005892c83df1b9f609a27b5ccf58aa45e2f7539694a95c7dc971548461`, `alpine/socat@sha256:c20bdf9720e300a0bf4995b28f795e45ff76ad1ad154a659e8e5f4e8e91e9ef6`, `ggml-org/embeddinggemma-2-GGUF` revision `6ea3e3a309d12a4779cfda98b8c19800d2d5da71`, file `embeddinggemma-2-Q8_0.gguf`, SHA-256 `2188ac1deca4b77dffefd603c2776a9d76d9d74ec01841392982ebb840b09135`.
- Write simple code: plain functions and small dataclasses. The import-rule test is extended, not relaxed.
- Normal use first. Failure handling goes to `docs/backlog.md`, except leaks.

**Acceptance tests come first.** Before any task of a pull request is built, the acceptance tests of all its tasks are written by an agent that won't build them, reviewed against the design, and locked. Each task's Step 0 is then only: run them and see them fail for the expected reason. Otherwise the acceptance loop from step 1's plan applies unchanged.

## One locked test must change

`tests/acceptance/test_task_04.py` uses `scan.pdf` as its example of an unsupported type. Task 11 makes PDF supported, so that one example becomes `drawing.dwg` and tag `accept-04` is replaced. **This needs the owner's approval with this plan.** Nothing else in that file changes.

## Deferred, on purpose

| Item | Where |
|---|---|
| Text recognition for scanned PDFs; they are skipped with reason `no_text` | non-goal |
| A time limit for reading one file. A damaged PDF could block reading until restart | failure handling in the backlog; worth doing soon |
| PowerPoint, OpenDocument, e-mail files | later |
| Reranking with a second model | only if the evaluation shows a need |

## Review Focus

1. **A PDF whose text comes out in the wrong order or without spaces:** still indexed, nothing crashes, and the amounts on an invoice can be found. Task 11.
2. **A spreadsheet with formulas, dates, empty rows and thousands of columns:** shown values are indexed, not formulas; dates are readable; size stays bounded. Task 11.
3. **Typing a Polish word without accents:** `umowe` still finds `umowa` at least by meaning, and never fails. Tasks 14 and 17.
4. **A question with no good answer:** search by meaning always finds something nearby, so weak matches are cut off and "No results." still happens. Task 18.
5. **Updating an existing installation:** files skipped earlier as unsupported are read after the update, and an outdated index is rebuilt, both without the owner doing anything special. Tasks 11 and 14.

## File Structure

```
src/kb/
  embedding/client.py       talks to the local model (new module)
  ingest/formats.py         PDF, Word and Excel to text
  ingest/embed.py           adds embeddings to stored chunks
  ingest/content.py         + front matter, format dispatch, PARSER_VERSION
  search/index.py           + word-form fields, vector field, index version
  search/query.py           + word forms, meaning, fusion
  evaluation.py             kb eval
opensearch/hunspell/pl_PL/  dictionary (committed, Apache 2.0 option) and its licence note
scripts/fetch-model, scripts/fetch-handbook
eval/handbook/              pages.txt, company.yaml, private.yaml, questions.yaml, baseline.json
eval/handbook/polish/       invented Polish documents
docs/evaluation.md          results of each measured change
```

Import rules to add: `embedding` may use `settings`; `ingest` may also use `embedding`; `evaluation.py` is top-level, like `worker.py`.

---

## Pull request 2A

### Task 11: PDF, Word and Excel

**Files:**
- Create: `src/kb/ingest/formats.py`, `tests/data/` (small handmade files and the script that made them)
- Modify: `src/kb/ingest/content.py`, `src/kb/ingest/reader.py`, `src/kb/ingest/scan.py`
- Test: `tests/unit/test_formats.py`, `tests/integration/test_ingest.py`, `tests/integration/test_sync.py`

**Interfaces:**
- Consumes: `parse`, `Skip`, `MAX_BYTES`
- Produces: `pdf_text(data: bytes) -> str`, `docx_text(data: bytes) -> tuple[str, str]` (title, text), `xlsx_text(data: bytes) -> str`; `SUPPORTED` with `.pdf`, `.docx`, `.xlsx`; new `Skip` reasons `no_text`, `encrypted`, `unreadable`; `PARSER_VERSION: int`; `MAX_TEXT = 5_000_000`

**Acceptance tests** (`tests/acceptance/test_task_11.py`):

| ID | Must be true | From the design |
|----|--------------|-----------------|
| AT-11.1 | English and Polish text from a PDF, a Word file and a spreadsheet can be searched, accents included | Content processing |
| AT-11.2 | A scanned, encrypted or damaged file is skipped with its own reason and doesn't stop the others | Content processing |
| AT-11.3 | A file skipped as unsupported before an update is read after it, without being touched | Sync |
| AT-11.4 | A private PDF is never opened | Private files |
| AT-11.5 | Reading a file never writes its content, name or path to a log, whatever library reads it | Private data |

- [ ] **Step 0: Write and lock the acceptance tests**, following the acceptance loop
- [ ] **Step 1: Create the test files** with a documented script run through `uv run --with fpdf2`: a Polish invoice PDF with a table, a two-page English PDF, an image-only PDF, an encrypted PDF, a truncated PDF, a Word file with headings and a table, and a workbook with two sheets, a formula with a stored value, a date and empty rows
- [ ] **Step 2: Write the failing unit tests**

```python
def test_invoice_pdf():
    text = pdf_text(read("faktura.pdf"))
    for word in ("Błyskawica", "298,08", "31.01.2026"):
        assert word in text

def test_word_keeps_order_of_paragraphs_and_tables():
    title, text = docx_text(read("policy.docx"))
    assert title == "Travel policy"
    assert text.index("Before the trip") < text.index("Hotel | 120") < text.index("After the trip")

def test_spreadsheet_shows_values_not_formulas():
    text = xlsx_text(read("budget.xlsx"))
    assert "Sheet: Costs" in text and "Rent | 1200 | 2026-01-31" in text
    assert "1450" in text and "=SUM" not in text

@pytest.mark.parametrize("name,reason", [
    ("scanned.pdf", "no_text"), ("encrypted.pdf", "encrypted"), ("truncated.pdf", "unreadable"),
    ("not-really.docx", "unreadable"), ("not-really.xlsx", "unreadable")])
def test_skips(name, reason):
    with pytest.raises(Skip) as e: parse(name, read(name))
    assert e.value.reason == reason

def test_front_matter_gives_the_title():
    assert parse("_index.md", b"---\ntitle: Finance\n---\n\nWelcome").title == "Finance"
    assert "title:" not in parse("_index.md", b"---\ntitle: Finance\n---\n\nWelcome").text
```

Also: text beyond `MAX_TEXT` gives `too_large`, checked while reading a spreadsheet so a small zipped file can't expand without limit; NUL characters and lone surrogates from any library are removed.

- [ ] **Step 3: Run; expect FAIL**
- [ ] **Step 4: Implement.** pypdf per page, pages joined by a blank line. python-docx `iter_inner_content()`, cells joined with ` | `; the title is the first Title or Heading 1 paragraph, otherwise the filename. openpyxl `read_only=True, data_only=True`, rows joined with ` | `, empty rows and trailing empty cells dropped, dates as ISO. Any library error becomes `unreadable`; log its type only.
- [ ] **Step 5: Write the failing integration tests, then implement:** `reader.py` checks the type before fetching, so unsupported files are never read; `scan.py` stores `f"{PARSER_VERSION}:{fingerprint}"` as `seen_fingerprint`, so a new parser version re-reads every file once
- [ ] **Step 6: Change the one example in `tests/unit/test_content.py`**; the controller changes the locked one, as approved
- [ ] **Accept: run `scripts/accept 11`; repeat the loop until it exits 0**
- [ ] **Step 7: Run everything; expect PASS. Commit: `feat: read PDF, Word and Excel files`**

---

### Task 12: Test collection and questions

**Files:**
- Create: `scripts/fetch-handbook`, `eval/handbook/pages.txt`, `company.yaml`, `private.yaml`, `questions.yaml`, `polish/*.md`
- Modify: `.gitignore` (`eval/*/downloaded/`)
- Test: `tests/unit/test_questions.py`

**Interfaces:**
- Produces: the question format below, and `load_questions(path: Path) -> list[Question]` in `src/kb/evaluation.py`

```yaml
- id: wifi-pl-en
  language: pl                 # of the question
  user: ana
  question: hasło do sieci dla gości
  relevant: [polish/siec.md]   # paths relative to this folder; empty if nothing answers it
  forbidden: []                # documents that answer it but this user may not see
  kind: paraphrase             # exact | forms | paraphrase | cross-language | near-duplicate | stale | none
  split: tune                  # tune | check
```

**Acceptance tests** (`tests/acceptance/test_task_12.py`):

| ID | Must be true | From the design |
|----|--------------|-----------------|
| AT-12.1 | There are at least 60 questions, a third or more in Polish, with every kind and both splits present in both languages | Search quality |
| AT-12.2 | Every relevant or forbidden path exists in the collection, and the named user may or may not see it, as stated | Search quality |
| AT-12.3 | No downloaded handbook page is tracked by git | Private data |

- [ ] **Step 0: Write and lock the acceptance tests.** They skip nothing when the download is missing: they fail and name `scripts/fetch-handbook`
- [ ] **Step 1: Choose about 150 pages** from finance, people policies, total rewards, hiring, legal and security; include long pages, near-duplicates and outdated ones. `fetch-handbook` downloads them through GitLab's API at the pinned commit, skips what is there, and keeps the licence file
- [ ] **Step 2: Write 25 invented Polish documents**, 100 to 600 words: leave, contracts, invoices, equipment, Wi-Fi, safety, business travel and so on. Include three near-duplicates, two outdated versions and two private ones. Every name and figure is obviously made up
- [ ] **Step 3: Write the questions.** Read each document first; write the question the way a colleague would ask, without copying its wording unless the kind is `exact`. At least 8 questions per kind except `near-duplicate` and `stale` (4 each), and at least 6 with `forbidden` documents. Include step 1's two known weak cases: `budget invoice`, and a match in a ten-word title against a short body match
- [ ] **Step 4: Check by hand** that no other document answers a question better than those listed. Record in the report how each question was checked
- [ ] **Accept: run `scripts/accept 12`; repeat the loop until it exits 0**
- [ ] **Step 5: Commit: `test: evaluation collection and questions`**

The reviewer of this task reads every question against its documents. A wrong answer key would make every later score meaningless.

---

### Task 13: `kb eval` and the baseline

**Files:**
- Create: `src/kb/evaluation.py` (rest), `eval/handbook/baseline.json`, `docs/evaluation.md`
- Modify: `src/kb/cli.py`
- Test: `tests/unit/test_metrics.py`, `tests/integration/test_evaluation.py`

**Interfaces:**
- Consumes: `scan`, `claim`, `ingest`, `project`, `search`, `load_questions`
- Produces: `recall_at(ranked: list[str], relevant: set[str], k: int = 10) -> float`, `reciprocal_rank(ranked, relevant, k=10) -> float`, `ndcg_at(ranked, relevant, k=10) -> float`; `evaluate(settings, folder: Path) -> Report`; command `kb eval [FOLDER] [--split tune|check] [--save]`, folder `eval/handbook` by default

**Acceptance tests** (`tests/acceptance/test_task_13.py`):

| ID | Must be true | From the design |
|----|--------------|-----------------|
| AT-13.1 | One command scores search and compares it with the saved baseline, per language and per kind | Goal 4, Search quality |
| AT-13.2 | If any user is shown a forbidden document, the command fails whatever the scores | Goal 1 |
| AT-13.3 | The evaluation never touches the owner's database or index | Private data |
| AT-13.4 | Running it twice gives the same scores | Goal 4 |

- [ ] **Step 0: Write and lock the acceptance tests**
- [ ] **Step 1: Write the failing metric tests** with values worked out by hand

```python
def test_metrics():
    ranked, relevant = ["x", "a", "y", "b"], {"a", "b"}
    assert recall_at(ranked, relevant) == 1.0
    assert recall_at(ranked, relevant, k=2) == 0.5
    assert reciprocal_rank(ranked, relevant) == 0.5
    assert ndcg_at(ranked, relevant) == pytest.approx((1/log2(3) + 1/log2(5)) / (1 + 1/log2(3)))
```

- [ ] **Step 2: Write the failing command tests** with a four-document collection in a temporary folder
- [ ] **Step 3: Implement.** The database is `kb_eval_<folder name>` and the index `kb-eval-<folder name>`, created on first use and reused, so later runs only process changes. The command scans, then works through the queues in its own process, then asks every question. Questions with no relevant document are left out of the averages and listed with how many results they returned. The exit code is 1 for a forbidden result, or if recall@10 or nDCG@10 drops by more than 0.02 in either language
- [ ] **Step 4: Save and describe the baseline** of today's keyword search in `docs/evaluation.md`, with the weakest kinds named
- [ ] **Step 5: Describe using your own files** in the README: a folder outside the project with the same four files. Results on them stay there
- [ ] **Accept: run `scripts/accept 13`; repeat the loop until it exits 0**
- [ ] **Step 6: Commit: `feat: score search quality with kb eval`**

---

### Task 14: Word forms in English and Polish

**Files:**
- Create: `opensearch/hunspell/pl_PL/` (`pl_PL.aff`, `pl_PL.dic`, `LICENSE.md`)
- Modify: `compose.yaml`, `src/kb/search/index.py`, `src/kb/search/query.py`, `src/kb/worker.py`
- Test: `tests/integration/test_word_forms.py`, `tests/integration/test_projection.py`, `tests/integration/test_search.py`

**Interfaces:**
- Produces: index fields `title.forms` and `text.forms` with analyser `forms`; `INDEX_VERSION: int`, stored in the mapping's `_meta`; `index_is_current(os_client, name: str) -> bool`

Dictionary: LibreOffice `dictionaries` commit `c78220a23be17268eb08040fdeb5f817776d520c`, SHA-256 `82973651651aa930335c865b339b98db376ca3dbf3a661b70b9eeb71fdf41dca` (`.aff`) and `c0848440599eb88e5aca500418d5f389e562ec2c157b63dbe39d354658ffba49` (`.dic`).

**Acceptance tests** (`tests/acceptance/test_task_14.py`):

| ID | Must be true | From the design |
|----|--------------|-----------------|
| AT-14.1 | Searching any form of `faktura`, `umowa`, `urlop`, `pracownik` or `hasło` finds documents with the other forms | Languages |
| AT-14.2 | `invoice` finds `invoices` and `policy` finds `policies`, and the reverse | Languages |
| AT-14.3 | A document with the exact word ranks above one with only another form | Languages |
| AT-14.4 | Starting the worker on an index from step 1 rebuilds it, and search then works | Architecture |

- [ ] **Step 0: Write and lock the acceptance tests**
- [ ] **Step 1: Mount the dictionary** read-only at `/usr/share/opensearch/config/hunspell/pl_PL`. The running container must be recreated; agree the moment with the controller
- [ ] **Step 2: Write the failing tests.** Word groups: `faktura faktury fakturze fakturę faktur fakturami`, `umowa umowy umowie umowę umów`, `urlop urlopu urlopy urlopów urlopem`, `pracownik pracownika pracownicy pracowników`, `hasło hasła haseł hasłem`, `sieć sieci siecią`, `invoice invoices`, `policy policies`. Test each pair both ways, in titles, bodies and PDF text, with accents stored either way
- [ ] **Step 3: Implement the analyser.** `forms`: `standard` tokenizer, `lowercase`, `hunspell` (`pl_PL`, `dedup`), `kstem`, `asciifolding`, `unique` on the same position. The dictionary needs composed accents, so normalise text and titles to NFC in `project` and queries in `search`
- [ ] **Step 4: Implement the query.** Two `cross_fields` clauses in a `should`, at least one required: the exact fields with boost 2, the `forms` fields with boost 1. Filter, collapse, paging and the Postgres check stay as they are
- [ ] **Step 5: Snippets.** If no query word occurs exactly, centre on the first word that shares its first `max(4, length - 3)` letters, accents folded
- [ ] **Step 6: Index version.** The worker calls `rebuild` at the start if `index_is_current` is false; `kb init` only says so
- [ ] **Step 7: Measure** with `kb eval` and try boosts 1.5, 2 and 3 on the `tune` split. Record the `check` scores in `docs/evaluation.md` and save the new baseline. If either language gets worse, stop and report
- [ ] **Accept: run `scripts/accept 14`; repeat the loop until it exits 0**
- [ ] **Step 8: Update the README** (file types, word forms, `kb eval`, what to run after updating). **Commit: `feat: match English and Polish word forms`**

**End of pull request 2A:** full review of the branch, then the owner merges.

---

## Pull request 2B

Before Task 15, Docker needs at least 4 GB of memory (Docker Desktop, Settings, Resources). Today it has 2 GB, and OpenSearch, Postgres and the model together use about 1.5 GB at rest.

### Task 15: The local model, cut off from the internet

**Files:**
- Create: `scripts/fetch-model`, `src/kb/embedding/__init__.py`, `src/kb/embedding/client.py`
- Modify: `compose.yaml`, `src/kb/settings.py`, `.env.example`, `.gitignore` (`models/`), `tests/unit/test_module_imports.py`
- Test: `tests/unit/test_embedding_client.py`, `tests/integration/test_model.py`

**Interfaces:**
- Produces: `Settings.model_url: str | None` from `KB_MODEL_URL`; `embed_passages(url: str, passages: list[tuple[str, str]]) -> list[list[float]]` (title, text); `embed_query(url: str, query: str) -> list[float]`; `EmbeddingUnavailable(Exception)`; `MODEL = "embeddinggemma-2-q8"`, `DIMENSIONS = 768`

**Acceptance tests** (`tests/acceptance/test_task_15.py`):

| ID | Must be true | From the design |
|----|--------------|-----------------|
| AT-15.1 | From inside the model container, no internet address can be reached | Goal 7 |
| AT-15.2 | A model address that isn't on this machine is refused | Goal 7 |
| AT-15.3 | The model's port listens only on `127.0.0.1` | Global Constraints |
| AT-15.4 | The model container's log holds neither passages nor questions | Private data |

- [ ] **Step 0: Write and lock the acceptance tests**
- [ ] **Step 1: `scripts/fetch-model`** downloads to `models/`, checks the SHA-256 and refuses a mismatch. It is the only step that needs the internet
- [ ] **Step 2: Compose.** Service `model` on network `model_internal` (`internal: true`), read-only mount of `models/`, options `--embedding --pooling mean -t 6 -c 4096 -b 2048 -ub 2048`, logging of requests off, memory limit 1 GB. Service `model-relay` on that network and the default one, published on `127.0.0.1:${KB_MODEL_PORT:-8081}`. Both are in profile `model`, so step 1's setup still works without them
- [ ] **Step 3: Write the failing client tests**, then implement with httpx: prefixes `title: {title} | text: {text}` and `task: search result | query: {query}`, at most 8 passages a request, vectors checked for count and length, every failure raised as `EmbeddingUnavailable` without text. `trust_env=False`, so no proxy is used
- [ ] **Step 4: Settings** accept only `127.0.0.1`, `localhost` and `::1`
- [ ] **Accept: run `scripts/accept 15`; repeat the loop until it exits 0**
- [ ] **Step 5: Commit: `feat: local embedding model without internet access`**

---

### Task 16: Embeddings for stored documents

**Files:**
- Create: `src/kb/ingest/embed.py`
- Modify: `src/kb/storage/schema.sql`, `src/kb/storage/jobs.py`, `src/kb/ingest/reader.py`, `src/kb/worker.py`, `src/kb/cli.py`
- Test: `tests/integration/test_embed.py`, `tests/integration/test_worker.py`

**Interfaces:**
- Consumes: Task 15
- Produces: columns `chunks.embedding real[]` and `chunks.embedding_model text`; job kind `embed`; `embed(conn, model_url: str, job: Job) -> None`, which raises on failure and leaves the job to the caller, like `project`

**Acceptance tests** (`tests/acceptance/test_task_16.py`):

| ID | Must be true | From the design |
|----|--------------|-----------------|
| AT-16.1 | A new document can be found by words before its embeddings exist | Content processing |
| AT-16.2 | Purging a document removes its embeddings from both stores | Goal 6 |
| AT-16.3 | Editing one paragraph of a long document computes only the changed chunks again | Content processing |
| AT-16.4 | Documents indexed before the model was set up get embeddings once it is | Content processing |

- [ ] **Step 0: Write and lock the acceptance tests**
- [ ] **Step 1: Schema,** repeatable in `migrate`: add both columns if missing, and replace the check on `jobs.kind`. Queue an `embed` job for every `indexed` document that has chunks without an embedding from `MODEL`; the worker does this at the start
- [ ] **Step 2: Write the failing tests,** including: a document made private while its embedding is computed stores nothing; an edit meanwhile discards the result and queues again; the model being down only delays the job
- [ ] **Step 3: Implement.** `ingest` keeps the embedding of a chunk whose text and title didn't change, and queues `embed`. `embed` reads the chunks, calls the model outside any transaction, then locks the document, checks state and version, stores, raises the version and queues `project`. `retry` treats `embed` like `project`: it never gives up, with at most 60 seconds between attempts
- [ ] **Step 4: A fourth worker lane,** only if `KB_MODEL_URL` is set
- [ ] **Step 5: `kb status`** shows how many documents still wait for embeddings
- [ ] **Accept: run `scripts/accept 16`; repeat the loop until it exits 0**
- [ ] **Step 6: Commit: `feat: compute embeddings in the background`**

---

### Task 17: Search by word and by meaning

**Files:**
- Modify: `src/kb/search/index.py`, `src/kb/search/query.py`, `src/kb/api/app.py`, `src/kb/cli.py`
- Test: `tests/unit/test_fusion.py`, `tests/integration/test_hybrid.py`, `tests/integration/test_no_leaks.py`, `tests/integration/test_api.py`

**Interfaces:**
- Produces: index field `embedding` (`knn_vector`, 768, cosine, HNSW on Lucene), `INDEX_VERSION` raised; `fuse(*rankings: list[str], k: int = 60) -> list[str]`; `search(..., vector: list[float] | None = None) -> list[Result]`; the API's answer gains `"notice": "keywords_only" | null`

**Acceptance tests** (`tests/acceptance/test_task_17.py`):

| ID | Must be true | From the design |
|----|--------------|-----------------|
| AT-17.1 | A question finds the right document without sharing a word with it, in the other language too | Languages |
| AT-17.2 | In a random company with a stale index, no user gets a document they shouldn't through search by meaning | Goal 1 |
| AT-17.3 | A private document is gone from the next search by meaning | Goal 6 |
| AT-17.4 | With the model down, search answers from keywords and says so | Search |

- [ ] **Step 0: Write and lock the acceptance tests.** AT-17.1 and 17.4 use the real model; the others use fixed vectors
- [ ] **Step 1: Write the failing fusion test**

```python
def test_reciprocal_rank_fusion():
    # a: 1/61 + 1/62, b: 1/62 + 1/61, c: 1/63, d: 1/63. Ties keep the keyword order.
    assert fuse(["a", "b", "c"], ["b", "a", "d"]) == ["a", "b", "c", "d"]
    assert fuse(["a", "b"], ["c", "b"]) == ["b", "a", "c"]
```

- [ ] **Step 2: Write the failing search tests,** extending the leak test with vectors: for each seed, every check is the only thing that stops at least one document found only by meaning
- [ ] **Step 3: Implement.** Ask OpenSearch for keyword and vector candidates in one `msearch`, both with the access filter; for the vector query it goes inside `knn`, so it applies during the search. Fuse, then run the existing check. Replace paging by depth: 50, then 100, 200 and 500 candidates per list, until the limit is filled or both lists end
- [ ] **Step 4: API and CLI.** The API embeds the question with a 3-second limit; on `EmbeddingUnavailable` it searches by keywords and sets the notice, which `kb search` prints as one line
- [ ] **Accept: run `scripts/accept 17`; repeat the loop until it exits 0**
- [ ] **Step 5: Commit: `feat: search by meaning together with keywords`**

---

### Task 18: Choose by measurement

**Files:**
- Modify: `src/kb/evaluation.py`, `src/kb/cli.py`, `src/kb/search/query.py`, `docs/evaluation.md`, `eval/handbook/baseline.json`, `README.md`, the design
- Test: `tests/integration/test_evaluation.py`

**Interfaces:**
- Produces: `kb eval --mode keyword|meaning|hybrid|all`; constant `MIN_SIMILARITY: float` in `query.py`

**Acceptance tests** (`tests/acceptance/test_task_18.py`):

| ID | Must be true | From the design |
|----|--------------|-----------------|
| AT-18.1 | One command compares keyword, meaning and hybrid search per language | Search quality |
| AT-18.2 | The default mode is the one that scored best on the saved results, in the weaker of the two languages | Search quality |
| AT-18.3 | A nonsense word gives no results | Chat rules |

- [ ] **Step 0: Write and lock the acceptance tests**
- [ ] **Step 1: Compare the three modes** on the `tune` split, and choose `MIN_SIMILARITY` there: the highest value that loses no relevant document among the first 10
- [ ] **Step 2: Score once on the `check` split** and record the table in `docs/evaluation.md`, with time per question and the questions that still fail. If hybrid isn't better than keywords in both languages, keep keywords as the default and say so
- [ ] **Step 3: Measure the cost:** time to embed the whole collection, memory of each container, and index size
- [ ] **Step 4: Documentation.** README: setting up the model, memory needed, how long embedding takes, what the notice means, and the architecture diagram. Design: mark what was decided
- [ ] **Accept: run `scripts/accept 18`; repeat the loop until it exits 0**
- [ ] **Step 5: Commit: `feat: use the best-scoring search by default`**

**End of pull request 2B:** full review, simplification pass and second review, as in step 1. The owner merges.
