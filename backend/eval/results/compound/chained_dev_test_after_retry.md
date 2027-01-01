# Compound questions (fastembed, offline)

Written chained questions: the second part refers to the first part's answer. correct = the key facts of both.

| split | mode | pairs | both parts correct | parts correct | both sources cited | split |
|---|---|---|---|---|---|---|
| dev | whole | 8 | 38% | 56% | 100% | 0 |
| dev | unchained | 8 | 62% | 81% | 100% | 8 |
| dev | split | 8 | 100% | 100% | 100% | 8 |
| test | whole | 8 | 62% | 69% | 88% | 0 |
| test | unchained | 8 | 62% | 81% | 100% | 8 |
| test | split | 8 | 100% | 100% | 100% | 8 |

> Re-run after the fix found by the held-out run above (a part that finds nothing now gets one rewritten search, as a whole question does). The first held-out run was 88 % (chained_dev_test.md).
