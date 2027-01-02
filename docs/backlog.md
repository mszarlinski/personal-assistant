# Backlog

Ideas that aren't designed yet. Each one gets its own spec, plan and pull request when it is picked up.

## Dashboard to manage and interact with workers

A web page for choosing what is indexed, seeing what the workers are doing, and talking to the assistant.

**Asked for**

1. Point the system at local folders and Google Drive folders to index.
2. A chat-like interface to ask questions and give the assistant commands, for example "summarise electricity invoices in directory invoices-2026/".

**To settle in the design**

- Who may use it. Choosing folders changes what everyone can find, so it needs an administrator role; tokens identify only ordinary users today.
- Adding a folder must also set who can see it, and show what would be indexed and skipped before anything is read.
- Whether the config files or the dashboard are the source of truth once both can change the same settings.
- Whether the dashboard's own buttons and messages are in English, Polish or both.
- How it shows failures without revealing the names of private files.

**Builds on:** the company config and preview from step 1, chat (step 3), Drive (step 4) and the metrics from the operations step.

**Changes the design:** a web UI is currently a non-goal.

## Commands that work through a whole folder

What the example command needs behind the chat interface. It is a separate feature because chat, as designed, answers from the few best-matching passages, while a summary of all invoices must read every one.

**Decided:** the invoices are mostly digital PDFs, so the first version reads PDF text (step 2) and doesn't need text recognition for scans, which stays a non-goal.

**Languages:** English and Polish, for commands and invoices alike. That includes Polish number and date formats such as `1 234,56 zł` and `31.12.2026`.

**To settle in the design**

- Finding every matching file the user may see, and saying which ones were left out and why.
- Pulling out fields such as date, amount and supplier, and adding them up in code, not with the language model, with a link to the source of each figure.
- Reading tables and amounts reliably from PDF text, where columns often run together.
- Reporting files with no readable text as left out, so that a total is never silently incomplete.
- Running as a background job with progress, because a local model needs a while for many files.
- Which commands exist. Read-only ones such as "summarise" fit the current design; anything that changes files does not.

## Failure handling for step 1

The first pull request covers normal use, plus every permission and private-file check. These cases come in later pull requests.

**Show problems**

- `kb status` doesn't show waiting work, or index updates that keep failing. Only the worker's output does.

**Test, and fix where needed**

- A full disk, for Postgres, OpenSearch and the worker.
- The computer sleeping or losing power during an import.
- A Postgres server that freezes completely: requests can hang until the API is restarted.
- A very slow OpenSearch: one search can take longer than 10 seconds.
- `kb worker` exits if Postgres or OpenSearch is down when it first starts.

**Fix first**

- A reading step that hangs, such as on a dead network disk, together with one lost database connection, stops the worker without any message. The process stays alive but does nothing, and purges stop. Limit how long it waits for its lanes, log it, and end the process.
- A reading step that hangs on its own is never reported. New files stay `pending`.

**Smaller problems**

- `kb private apply` can report a failure after the rules were stored, if Postgres fails right afterwards.
- Stopping the worker during a large scan takes 10 seconds and wrongly advises rebuilding the index.
- An index deleted while the worker runs isn't recreated until a restart or a rebuild.
- An invalid `KB_INDEX_NAME` gives advice about Docker instead of naming the setting.
- Ctrl-C in the first half second of `kb worker` prints a traceback.

**Known gaps**

- A write to OpenSearch that stalls for over two minutes can put purged text back in the index. Search still hides it, and `kb index rebuild` removes it. A regular comparison of the index with Postgres would find it.
- An edited file can wait up to 10 minutes if an earlier attempt to read it fails at the same moment.
- A file can stay marked as failed after some outages until it is edited.
- A file that crashes the worker is tried first again after every restart.
- If a disk is removed but its empty folder stays behind, its documents are removed from search until it returns.
- Linux: some files with accented names are listed but can't be read.

## Small follow-ups from the step 1 review

- **Decide:** `GET /connections` shows every connection's name and status to any signed-in user, even for folders they can't see. An administrator role, needed for the dashboard, would settle it.

## Reading files: known gaps

- Word: headers, footers, footnotes, text boxes, automatic list numbers such as "§ 3", and text inside custom XML are not read. A table inside a table cell becomes one line.
- PDF: words split by a hyphen at the end of a line are not joined.
- Excel: later passages of a long table don't repeat the column names; durations and very small numbers look unusual; formulas saved without a value are empty.
- After an update that changes how files are read, new and edited files wait until all others have been read again. Reading them first would help with large collections.
- There is no time limit for reading one file, so a damaged one could hold up all others until the worker is restarted.

## Search: known gaps

- An amount with a point for thousands, `3.650,00`, isn't recognised as 3650.00.
- A whole amount and the same one with decimals don't match: `250` doesn't find `250,00`.
- The file name can't be searched if the document has a title of its own.
- A code joined by `_`, such as `FV_2026_17`, is one word. Searching for a part of it finds nothing.
- Part of a date doesn't find the whole date: `31.01` misses `31.01.2026`.
- `wifi` doesn't find `Wi-Fi`.
- Long questions also match on small words such as "the" or "w". That adds weak results, and a preview can show the passage around such a word instead of the important one.
- Short words that end in "s" lose it, so `NAS` or `POS` also find texts with the Polish words "na" and "po". The exact word comes first.
- A date written as `31.01.2026r.` isn't found by `31.01.2026`.
- Whole amounts also miss Excel cells shown with two decimals: `1750` doesn't find `1750.00`.
