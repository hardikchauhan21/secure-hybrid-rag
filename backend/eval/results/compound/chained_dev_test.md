# Compound questions (fastembed, offline)

Written chained questions: the second part refers to the first part's answer. correct = the key facts of both.

| split | mode | pairs | both parts correct | parts correct | both sources cited | split |
|---|---|---|---|---|---|---|
| dev | whole | 8 | 38% | 56% | 100% | 0 |
| dev | unchained | 8 | 62% | 81% | 100% | 8 |
| dev | split | 8 | 100% | 100% | 100% | 8 |
| test | whole | 8 | 62% | 69% | 88% | 0 |
| test | unchained | 8 | 62% | 81% | 100% | 8 |
| test | split | 8 | 88% | 94% | 100% | 8 |

> First run on the held-out questions (test). The one miss led to a fix; see chained_dev_test_after_retry.md.
