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
