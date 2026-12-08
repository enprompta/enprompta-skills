# Labeling guide

The labels are the ruler. If they're noisy, every metric downstream is noisy,
and no judge can be more reliable than the people it's measured against.

## The sheet

`sample` writes `labels.csv` with columns:

| Column | Who fills it | Meaning |
|---|---|---|
| `id`, `split`, `input`, `output`, `reference` | the script | the item. Don't edit. |
| `label` | reviewer | `pass`, `fail` or `unsure`. Also accepted: `p`/`f`, `yes`/`no`, `1`/`0`, `good`/`bad`. |
| `reviewer` | reviewer | your name. If blank, the file name is used. |
| `notes` | reviewer | one line on *why* it fails. This is what you'll later turn into the judge's rubric. |
| `score` | optional | a 0–1 score. Add the column if you want rank correlation with a scoring judge. |

- **Blank** rows are skipped and counted.
- **`unsure`** rows are skipped and counted. Use it freely. A forced guess is
  worse than no label.
- One sheet per reviewer is simplest. Pass them all to `measure --labels a.csv b.csv`.

## Rules for reviewers

1. **Label blind.** Don't look at what the judge said. The sheet doesn't
   include it, so don't go and find it.
2. **One question.** Label only the dimension being calibrated, e.g. "Is
   every refund fact correct?" An answer that is correct but badly written is
   a `pass` for correctness.
3. **Write the bar down first.** Before labeling, agree two or three sentences
   on what fails, with one example each. Re-read them halfway through.
4. **Fail when a customer would be misled.** Don't fail on style preferences.
5. **Don't relabel after seeing the judge.** If you realise a label was
   wrong, fix it, but only for the reason the label was wrong, never because
   the judge disagreed. `measure` records a hash of the labels so changes are
   visible.

## Two reviewers

Have a second person label 20 or more of the same items in their own copy of
the sheet. `measure` reports Fleiss' κ between reviewers.

- Below about 0.6, the rubric is ambiguous. Fix the rubric and relabel before
  judging the judge.
- When reviewers split on an item, it counts as `fail`. A disputed answer is a
  potential defect.

## How many

| Goal | Labeled items | Answers labeled `fail` |
|---|---|---|
| A first look | 50 | 10+ |
| A gate you can rely on | 100–200 | 30+ |

The false-accept rate is measured only over answers people failed. With 10 of
them, its 95% interval is about ±25 points. With 40, about ±12. If failures are
rare in your traffic, stratify by an earlier judge verdict (`sample
--verdicts`) so the sample holds enough of them.
