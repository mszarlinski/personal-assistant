# How good is search?

`kb eval` asks 82 fixed questions about a fixed collection of documents and scores the answers. Every change to search is judged by it: the scores before and after decide, not the impression from a few searches.

The collection is in `eval/handbook`: about 160 English pages of GitLab's public handbook, and 25 invented Polish documents. Each question in `questions.yaml` says who asks it and which documents answer it. Some questions have no answer that this person may see.

## What is measured

Only the first 10 results count. Each score is between 0 and 1, where 1 is perfect, and is averaged over the questions.

- **Recall** says how many of the right documents were found. If a question has two right documents and one of them is among the first 10 results, its recall is 0.5. It doesn't matter in which place.
- **MRR** (mean reciprocal rank) says how far down the first right document is. First place gives 1, second place 1/2, fifth place 1/5. Other right documents don't count.
- **nDCG** (normalised discounted cumulative gain) looks at the places of all right documents. It is 1 if they all come first, and falls for each one that is lower down or missing. A single right document in second place gives 0.63, in tenth place 0.29.

Leaks are checked too, on every question. If anyone is shown a document they must not see, the command says so first and fails, however good the scores are.

## Running it

Load the settings as described in the README, then:

```sh
scripts/fetch-handbook          # once; downloads the pages
uv run kb eval                  # compare with the saved baseline
uv run kb eval --split tune     # score only the questions for trying things out
uv run kb eval --save           # keep the scores as the new baseline
```

- A run takes about 20 seconds. Only new and changed files are read, but the index is built again every time, so that leftovers of earlier versions can't influence the scores.
- The evaluation has its own database, `kb_eval_handbook`, and its own index, `kb-eval-handbook`. It never touches yours.
- The report has a line for all questions, each language and each kind of question, with the change from the baseline in brackets. Below it are the questions to look into, by their ID in `questions.yaml`.
- The command fails (exit code 1) after a leak, or if recall or nDCG falls by more than 0.02 in either language. `--save` accepts lower scores, but never a leak.
- If the questions changed since the baseline was saved, the scores are shown but not compared, and the command doesn't fail because of them.
- If documents, `company.yaml` or `private.yaml` changed, the scores are still compared, and the report says that a difference may not come from search.

Try changes out on the `tune` questions and confirm them on the `check` questions. Choosing by the `check` scores would make them worthless as a confirmation. Always run `--split check` before accepting a change: a run without `--split` applies the limits only to all questions together, which can hide a drop in the `check` questions.

The scores don't depend on where the project folder is: documents that score equally are ordered by title.

## Today's baseline: words in any form

Search now also matches other forms of a word, such as `umowie` for `umowa` and `policies` for `policy`. Before, a word had to be written the same way, apart from accents and capitals. Each cell shows before → after.

| Questions | Number | Recall | MRR | nDCG |
|---|---|---|---|---|
| all | 66 | 0.652 → 0.689 | 0.544 → 0.612 | 0.558 → 0.614 |
| English | 32 | 0.688 → 0.703 | 0.594 → 0.639 | 0.606 → 0.639 |
| Polish | 34 | 0.618 → 0.676 | 0.497 → 0.586 | 0.514 → 0.590 |
| exact words | 11 | 1.000 → 1.000 | 0.909 → 0.909 | 0.933 → 0.933 |
| other word forms | 14 | 0.821 → 0.893 | 0.638 → 0.845 | 0.648 → 0.802 |
| paraphrase | 12 | 0.542 → 0.583 | 0.422 → 0.490 | 0.425 → 0.480 |
| other language | 13 | 0.000 → 0.000 | 0.000 → 0.000 | 0.000 → 0.000 |
| near-duplicates | 8 | 0.875 → 0.875 | 0.875 → 0.875 | 0.875 → 0.875 |
| old and new versions | 8 | 0.875 → 1.000 | 0.615 → 0.708 | 0.679 → 0.783 |

The other 16 questions have no right document, so they have no score. No forbidden document was shown.

**What got better.** 12 of the 66 questions have a better nDCG: 4 in English and 8 in Polish. None has a worse one. In other forms of a word, that is 6 of 14 questions, so this gain is unlikely to be chance. Most other lines move by only one or two questions, which can be chance, and so can the English recall. The 35 `check` questions confirm the gain: nDCG 0.520 → 0.589.

**What got worse.** Five of the 16 questions without an answer get more results: "drukarka" rose from 1 to 5, "sala-jedwab" from 1 to 14. Two right documents that were already below the first 10 fell a few places further ("laptop-do-iranu", "odlaczenie-francja").

**How much more the exact word counts.** 1.5 times, because it scored best on the `tune` questions: nDCG 0.642, against 0.639 for 1, 0.634 for 2 and 0.633 for 3. These differences come from a place or two in a few questions, so any of these values would do.

**Amounts** match with a decimal comma or point. No question asks for one, so the scores don't show it; tests do.

**Time.** A search takes about 50 ms on average, as before.

Today's search is worst at:

- **Questions in the other language.** It finds none of them. "minimalna długość hasła" doesn't lead to the English password page, and "who is the first aider" doesn't lead to the Polish page about accidents.
- **Questions in other words than the document.** About half of the right documents are found. "can I have a second job in the evenings" has its page in 19th place, and "dostawca przysłał mi drogie wino, mogę je zatrzymać?" finds none of its three documents.
- **Saying that there is no answer.** "can I bring my dog to the office" gives at least 50 results, and none of them answers it.
