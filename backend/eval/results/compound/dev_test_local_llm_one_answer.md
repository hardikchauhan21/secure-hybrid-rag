# Compound questions (fastembed, local LLM)

Two golden questions of the same user joined as one; correct = the key facts of both.

| split | mode | pairs | both parts correct | parts correct | both sources cited | split |
|---|---|---|---|---|---|---|
| dev | whole | 17 | 35% | 53% | 65% | 0 |
| dev | split | 17 | 53% | 62% | 65% | 17 |
| test | whole | 18 | 44% | 67% | 89% | 0 |
| test | split | 18 | 83% | 92% | 94% | 18 |

> Before per-part LLM answers: the LLM answered the whole question from every part's sources at once.
