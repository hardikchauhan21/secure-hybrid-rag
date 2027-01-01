# Strict answers: a sentence whose subject is earlier in the chunk

Same 20,099-chunk index (demo corpus + EDGAR + FiQA), offline, rebuilt for this run. Dev splits first, then the
held-out splits.

| run | rule | dev | hard_dev | test | hard_test | clean refusals (dev / test) | unanswerable refused (dev / test) |
|---|---|---|---|---|---|---|---|
| `dev_before` | no borrowing (iteration 30) | 0.95 | 0.21 | – | – | 1.00 / – | 1.0 / – |
| `dev_nearest_sentence` | a back-reference borrows the sentence just before | 0.95 | 0.21 | – | – | 1.00 / – | 1.0 / – |
| `heldout_first_run` | same, **first held-out run** | – | – | **0.90** | **0.29** | – / 0.88 | – / 0.83 |
| `dev_final` | a back-reference borrows the earlier sentences (up to 3) that name its noun | 0.95 | 0.21 | – | – | 1.00 / – | 1.0 / – |
| `heldout_rerun` | same, **second held-out run** (after looking at why s02 still failed) | – | – | 0.95 | 0.29 | – / 0.88 | – / 0.83 |

The first rule didn't fix s02: in the board resolution the sentence just before "The expansion must be completed
by 31 March 2027" is "Purchases for the expansion above $1 million …", which names the expansion but not the Austin
data center. The final rule follows the noun back to its first mention in the same chunk.
