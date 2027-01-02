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

**Compare runs from the same project folder.** When documents score equally, search orders them by an ID that depends on where the files are. In another folder, the Polish nDCG came out 0.011 lower with the same documents. Before judging a change in a new checkout, run `kb eval` there without the change.

## Today's baseline: keyword search

| Questions | Number | Recall | MRR | nDCG |
|---|---|---|---|---|
| all | 66 | 0.652 | 0.554 | 0.566 |
| English | 32 | 0.688 | 0.599 | 0.610 |
| Polish | 34 | 0.618 | 0.512 | 0.525 |
| exact words | 11 | 1.000 | 0.955 | 0.966 |
| other word forms | 14 | 0.821 | 0.638 | 0.648 |
| paraphrase | 12 | 0.542 | 0.422 | 0.425 |
| other language | 13 | 0.000 | 0.000 | 0.000 |
| near-duplicates | 8 | 0.875 | 0.875 | 0.875 |
| old and new versions | 8 | 0.875 | 0.635 | 0.695 |

The other 16 questions have no right document, so they have no score. No forbidden document was shown.

Today's search is worst at:

- **Questions in the other language.** It finds none of them. "minimalna długość hasła" doesn't lead to the English password page, and "who is the first aider" doesn't lead to the Polish page about accidents.
- **Questions in other words than the document.** About half of the right documents are found. "can I have a second job in the evenings" has its page in 19th place, and "dostawca przysłał mi drogie wino, mogę je zatrzymać?" finds none of its three documents.
- **Other forms of a word.** The right document is usually found, but often not first, because the other words of the question have to find it. "gdzie znajdę apteczkę" doesn't find the page that says "Apteczki wiszą w szatni".
- **Saying that there is no answer.** "can I bring my dog to the office" gives at least 50 results, and none of them answers it.
