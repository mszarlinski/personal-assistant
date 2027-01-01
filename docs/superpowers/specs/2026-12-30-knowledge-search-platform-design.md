# Company knowledge search platform: design

Status: approved 2026-12-31

Decisions are marked **[agreed]** (chosen by the project owner) or **[proposed]** (the designer's call, open to change).

## Intent

The owner wants to learn how to build enterprise-grade AI infrastructure **[agreed]**. The vehicle is a platform that connects to where a company keeps its knowledge, indexes it, and lets people search it and talk with the documents **[agreed]**. AI agents can use it later through an MCP server.

The owner already knows distributed systems and wants a simple architecture **[agreed]**. Effort therefore goes into permission-aware retrieval, trustworthy answers and measured quality. The sync engine stays lean.

## Goals

"Enterprise-grade" is defined by eight demonstrable properties **[proposed]**:

| # | Property | Demonstration |
|---|----------|---------------|
| 1 | No leaks | A file unshared in Drive disappears from that person's results within 2 minutes; a folder-level change, within 10 minutes |
| 2 | Survives failure | Kill the worker mid-sync, restart it, and the index matches a clean sync |
| 3 | Explains itself | One command says why a document is or isn't visible to a user; every search is audited |
| 4 | Measured quality | One command scores retrieval and compares it with a saved baseline |
| 5 | Extends cleanly | A new connector passes a shared contract test suite with no core changes |
| 6 | Private stays out **[agreed]** | A file marked private is never read or indexed; marking an indexed file private hides it immediately and purges it within 2 minutes |
| 7 | Nothing goes to a public AI model **[agreed]** | The model runs on the owner's machine with no internet route; a test proves it cannot reach the outside |
| 8 | Trustworthy answers | Answers cite only passages the user may open; claims without a citation are visibly flagged; correctness, citation support and "not found" behaviour are measured |

The time limits assume the worker is running, Drive is reachable and the connection is authorised. Otherwise see "Google Drive" below for what is hidden and when.

## Non-goals

- Hosted AI models, for chat, embeddings, query rewriting or grading **[agreed]**
- Fast answers: on this hardware, correctness comes before speed
- Serving more than one company: one deployment serves one company **[agreed]**
- Web UI, billing, Kubernetes, multi-region deployment
- Real Google Workspace directory or domain-wide connection
- Writing back to any source
- Chat that takes actions; it only answers questions
- OCR: scanned PDFs are recorded as "no extractable text", not silently dropped

## Anti-goals

- A demo that looks right but leaks a document
- Confident answers that the documents do not support
- Frameworks that hide the parts worth learning (sync, permissions, retrieval, answering)
- Tuning search by feel

## Approaches considered

- **A. Postgres only**, for content, permissions, keywords and vectors. Simplest, and revocation is one transaction. Basic keyword ranking. This was the designer's recommendation.
- **B. Postgres plus OpenSearch.** Better ranking and closer to large deployments, but permissions live in two places. **Picked by the owner [agreed].**
- **C. Live queries to each source, no index.** Nothing to sync, but cross-source ranking is hard and most of the learning is skipped.

For talking with documents:

- **Existing assistant through MCP.** Quick to build, but the assistant controls citations and conversation.
- **Our own chat service.** More work, and it teaches the parts that make answers trustworthy. **Picked by the owner, with MCP added later [agreed].**

## Architecture

```
Drive ──┐
        ├─ connector → worker → Postgres ──→ OpenSearch
Files ──┘              (source of truth)   (rebuildable copy)
                              ↑                  ↓
                              └─ final check ─ search ← chat ← API ← CLI / MCP
                                                          ↓
                                                    local model
```

One Python codebase **[proposed]**, two processes (API and worker), with Postgres and OpenSearch in Docker Compose. The job queue is a Postgres table. The worker runs two independent lanes: a fast one for change polling, permission updates and purges, and a slow one for parsing and embedding. Slow work therefore can't delay a revocation.

### Private files and folders

The owner can specify files and folders that must not be indexed **[agreed]**. The details are **[proposed]**.

One git-ignored rules file covers all connections. It takes effect through a CLI command, `private apply`, which validates it, stores the rules in Postgres in one transaction and confirms. The API and worker read only that stored copy:

```yaml
private:
  files:                    # filesystem connection: paths and patterns
    - ~/Documents/company/hr/
    - "**/*salary*"
  drive:                    # Drive links or IDs, because names are not unique
    - https://drive.google.com/drive/folders/<id>
```

- **Private always wins.** A private folder covers everything beneath it, and no other rule can re-include part of it.
- **Checked before reading.** Connectors apply the rules before fetching content, and the worker checks again before storing. Drive necessarily returns the names of private items; these are discarded, never stored or logged.
- **Matching** ignores upper and lower case and compares normalised real paths, so `/HR/` and `/hr/` are the same. `private apply` warns loudly about any rule that matches nothing.
- **Marking something private later** hides it immediately, because the final check also applies the rules. Its text, chunks, embeddings and every chat answer that relied on it are then purged from Postgres and OpenSearch.
- **Unmarking** makes an item eligible again at the next sync.
- **Moving an item into a private folder** has the same effect as marking it, once sync sees the move.
- **An invalid rules file** is rejected by `private apply` with a clear error saying nothing changed, and the stored rules stay in force. If no rules have ever been applied, nothing is indexed; an empty list must be applied deliberately.
- **Built-in exclusions:** hidden files, `.git`, `.env` files and private keys.
- **Aliases:** symlinks and Drive shortcuts are never followed, so they can't expose a private target.
- **Preview:** a CLI command lists what a sync would index and what it would skip, without reading content.

Limit: a separate copy of a private file elsewhere is not recognised.

### Connector interface

A connector does three things:

1. **List** everything in its configured scope, for first import and reconciliation.
2. **Report changes** since an opaque cursor: upserts, deletions and permission changes.
3. **Fetch** an item's content.

Each item carries a stable source ID, title, link, modified time, content fingerprint and access list. Connectors never touch the database or index. They raise distinct errors for "retry later", "reconnect needed" and "this item is unreadable".

**Filesystem.** Scans configured root folders on an interval; the scan is authoritative. A missing or unreadable root is a connection error, never treated as an empty folder, so an unmounted disk doesn't purge the index. File events are an optional later speed-up. Identity is the path, so a rename is a delete plus an add. Access comes from a config file mapping folders to groups; the most specific folder wins and unmapped folders are visible to nobody **[proposed]**.

**Google Drive.** Personal account, individual sign-in, read-only **[agreed: personal account]**.

- Google's read-only permission covers the whole Drive, so the connector processes only configured folder IDs and discards everything else before storing it.
- It polls the change feed every 30 seconds. When a folder changes, or moves, it marks everything beneath it "permissions unverified" and re-reads those permissions. Anything still unverified after 10 minutes is hidden until the re-read succeeds. Whether My Drive also reports each affected descendant is undocumented, so this is tested on a real account.
- A full reconciliation runs nightly to catch anything the feed missed.
- Google Docs are exported as text; other files are downloaded.
- With the Google app in "testing" mode, authorisation expires after 7 days. The connection then shows as "reconnect needed" and its documents are hidden until it is reconnected, because their permissions can no longer be checked. If Drive is merely unreachable, they stay searchable for up to 24 hours after the last successful sync **[proposed]**.
- Google only provides a file's sharing list to people who can share it. Files without a readable list are not searchable and are reported as "permissions unreadable".
- Tokens are encrypted at rest, with the key supplied through the environment.

### Sync

- A content or permission change and its indexing job are written in the same Postgres transaction.
- The cursor advances only after its page of changes is stored. Replays are harmless because writes are idempotent.
- Each document has a version number. OpenSearch rejects writes older than what it holds, and jobs for the same document run one at a time. Each job re-reads the current Postgres state just before writing. Deleted and purged documents leave a content-free marker in Postgres, so a delayed job can't bring them back.
- Failed jobs retry with increasing delays, then move to a visible failed state. One bad file never blocks a sync.
- Permission-only changes update the index without re-embedding.

### Content processing

Parse with an existing library, split into chunks, embed, index. Formats: Markdown, plain text, PDF, DOCX, XLSX, Google Docs. Oversized files are recorded as skipped, with the reason.

Embeddings are computed by a local model behind an interface, so building the index sends nothing to a third party **[proposed]**. Each index records its model and chunking settings. Changing either rebuilds the index from Postgres with search offline, which is acceptable here.

### Languages

English and Polish must both be supported, in documents, searches and chat **[agreed]**. The details are **[proposed]**.

- **Accents are optional** when searching: `zazolc` finds `zażółć`. This is part of step 1.
- **Word forms match** in both languages: a search for `faktura` also finds `faktury` and `fakturze`, and `invoice` finds `invoices`. Step 2 adds this to keyword search, keeping exact matches ranked first. Polish uses a spelling dictionary that OpenSearch can read by itself; its Polish plugin proved unreliable in tests.
- **The embedding model must be multilingual**, so a question in one language can find a document in the other.
- **Chat answers in the language of the question**, whatever the language of the sources. Citations show the original text.
- **The chat model is chosen on both languages.** Small models are often weaker in Polish, so its scores are reported separately and a model that fails in Polish isn't chosen.

### Identity and permissions

A config file defines one company's users and groups **[agreed: one company, simulated]**. It loads through a directory interface that a real Workspace directory could implement later.

| Content | Who can see it |
|---------|----------------|
| A slice of a public company handbook, plus handmade awkward files | Various groups, to exercise the permission rules |
| The owner's own local files | Only a group containing the owner's simulated user, unless configured otherwise **[proposed]** |

- For Drive files, Drive's own sharing list decides who can see them **[proposed]**. The folder mapping applies only to local files.
- Access lists hold user and group IDs. Emails in Drive sharing lists map to simulated users; unknown emails grant nothing.
- "Anyone with the link" does not make a document searchable; only named access does **[proposed]**.
- Group membership is read from Postgres at query time, so removing someone from a group takes effect immediately.
- Anything missing or ambiguous means no access.
- The user comes from a signed token issued by a local development command, never from a request parameter.

### Search

1. Resolve the token to a user and their current groups.
2. Run keyword and vector searches in OpenSearch, both filtered by access list **during** the search, not afterwards.
3. Merge the two rankings by reciprocal rank fusion.
4. Recheck the candidates against Postgres: still exists, not private, still permitted, permissions verified, connection not stale or awaiting reconnection.
5. Drop failures, refill from remaining candidates, and return title, link, snippet and source.
6. Write an audit record.

**Known limit [agreed]:** ranking uses how common a word is across all documents, including ones the user can't see. The order of results can therefore hint that some hidden document uses a word, though never which one or what it says. Ignoring word rarity would close this, but make results worse for everyone. It can be changed later with one index setting and a rebuild.

If Postgres is unavailable, search fails. It never returns unchecked results. If the embedding model is unavailable, search falls back to keywords and says so in the response.

### Chat

Users ask questions and follow-ups about the documents **[agreed]**. For each turn:

1. Load the conversation, which only its owner can open. Answers whose sources include a document the user can no longer see are hidden from the user and withheld from the model, for as long as access is missing **[proposed]**. This check runs on every read of the history.
2. Rewrite a follow-up as a standalone question, so "does that apply to contractors?" can be searched.
3. Run the search above, with every permission and private-file check. This happens on every turn.
4. Send the question, the remaining conversation text and the retrieved passages to the model, with each passage numbered. The model is told to cite passage numbers. Passages from earlier turns are not resent.
5. Stream the answer, then validate its citations: a number that matches no supplied passage is removed, and each cited passage is compared with the sentence citing it. Valid citations link to the source documents.
6. Store the answer with its sources: every document supplied this turn, plus the sources of every earlier answer sent to the model. A "summarise that" answer is therefore hidden or purged along with the document it came from.
7. Write an audit record holding the user's original question. The rewritten question is stored only with the answer and purged with it.

Rules:

- Vector search nearly always returns something, so results below a relevance threshold, tuned on the unanswerable questions, are discarded. If nothing is left, chat says so without asking the model for an answer. If the passages don't answer the question, the model is instructed to say that.
- Sentences with no valid citation, or whose passage doesn't appear to support them, are flagged. Small models cite less reliably than large ones, so this check is ours and is itself measured.
- Document text is treated as untrusted. The model has no tools, so instructions hidden in a document cannot trigger actions, and links are shown only from our own citation data.
- If the model is unavailable or declines, chat says so and shows the search results instead.
- Each turn has limits on passages, answer length and time. One answer is generated at a time; others queue.

**Model:** a small open-weight model running locally **[agreed: local]**.

- The target is an ordinary laptop without usable graphics acceleration. That points to models of roughly 3 to 8 billion parameters, compressed to about 3 to 6 GB **[proposed]**.
- At the start of the chat step, two or three candidates are measured on the real questions for correctness, citation support, "not found" behaviour and speed. The numbers decide.
- The model runtime runs in Docker on a network with no internet route **[proposed]**. Model files are downloaded separately, in advance, at pinned versions with checksums. The same applies to the embedding model.
- Passages are few and short, because reading them is a large part of the wait on this processor.
- The model sits behind a small interface, so a stronger machine can use a larger local model. No hosted implementation is provided.

### Interfaces

- **HTTP API:** search, chat, connection status, health.
- **CLI:** issue a token, connect Drive, sync, preview private rules, search, chat, explain visibility, rebuild the index, run the evaluation.
- **MCP server:** search as a specific user, through the same API and checks. Whatever assistant connects receives the passages, and the platform cannot see where that assistant sends them. It is therefore off by default, reachable only from this machine, and documented for use only with assistants running a local model **[proposed]**.

### Observability

Structured logs and metrics cover sync lag, job failures, index lag, search and answer latency, tokens per second and results dropped by the final check. A rising drop count means the index is falling behind. Audit records hold user, query, returned document IDs and time; they never hold document content.

## Search quality

- About 50 handbook questions with known relevant documents, committed to the repo.
- About 15 questions on the owner's files, kept out of version control.
- At least a third of the handbook questions are in Polish, some of them about Polish documents and some about English ones. The handbook is in English, so Polish test documents are added. Scores are reported per language **[proposed]**.
- Questions cover exact terms, paraphrases, near-duplicates, stale pages, and questions with no answer available to that user.
- Metrics: recall@10, MRR and nDCG@10, reported separately for the handbook and the owner's files.
- Keyword-only, vector-only and hybrid are compared, so hybrid has to earn its place.

### Answer quality

The same questions, plus multi-turn ones, score whether the answer is correct, whether its citations support it, and whether it admits when there is no answer. A small local model is a weak judge, so scoring uses expected facts and expected sources for each question, plus hand-grading of a sample. Because runs are slow, a short set of about 10 questions is used during development and the full set before accepting a change.

## Private data

The owner's files, the questions about them, tokens, the private rules and local config are git-ignored. Logs contain document IDs, not titles or text. The handbook's licence must be checked before any of its pages are committed; by default a script downloads them.

The only outside service the running platform contacts is Google, for the Drive connection.

Development uses the handbook and handmade files only. The owner's files, and logs or results derived from them, stay outside the project folder, because an AI coding assistant working in the project would send whatever it reads to its provider **[proposed]**.

## Testing

Every implementation task in every build step starts with acceptance tests derived from this design **[agreed]**. They are written and locked before the code, and one command runs them, so an AI agent can implement, check and correct its own work. The agent may not change a locked test; disagreements go to the owner.


- **Permissions:** generated combinations of users, groups and access lists, checked against a simple reference implementation. Any leak fails the build.
- **Private items:** a planted private file must never be opened, and its unique text must never appear in the database, index, logs, search results or model requests. Also covers marking, moving, and an invalid rules file.
- **No outside model:** from inside the model container, connections to the internet fail; configuration pointing at a non-local model address is rejected.
- **Chat:** revoked access mid-conversation, including follow-up answers that repeat the revoked document; hidden instructions in a document, unanswerable questions, model outage.
- **Stale index:** revoke access in Postgres, leave OpenSearch untouched, and confirm the document is not returned.
- **Failed permission refresh:** unshare a folder while the fake Drive returns rate-limit errors, and confirm its files are hidden within 10 minutes.
- **Busy worker:** revoke and mark private during a large import, and confirm the time limits hold.
- **Crash recovery:** kill the worker at each stage and compare the result with a clean sync.
- **Connectors:** a shared contract suite run against the filesystem, a fake Drive, and a minimal in-memory third connector.
- **Real Drive:** a manual revocation check using a second free Google account mapped to a simulated employee.

## Build order

Each step ends with something that works.

1. **Thin path:** filesystem to keyword search through the API and CLI, with private rules, permissions and the final check included.
2. **Search quality:** handbook corpus, evaluation command, embeddings, hybrid search.
3. **Chat:** cited answers, follow-ups, answer evaluation.
4. **Drive:** sign-in, change feed, permission mapping, private items, revocation.
5. **Operations:** crash tests, metrics, the explain command.
6. **Agents:** MCP server.

## Left to the builder

Libraries and pinned versions, table and index schemas, chunk size, the embedding model (chosen using the evaluation), size limits, and retry timings.
