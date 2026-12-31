# Sources that disagree

| Setup | Split | Contradictions caught | False alarms | Seconds |
|---|---|---|---|---|
| rules | dev | 16 / 22 (73%) | 0 / 22 | 0.0 |
| rules | test | 13 / 24 (54%) | 0 / 24 | 0.0 |
| rules | test2 | 0 / 6 (0%) | 0 / 6 | 0.0 |
| rules+judge (qwen2.5-7b-instruct), shared words | dev | 17 / 22 (77%) | 1 / 22 | 33.7 |
| rules+judge (qwen2.5-7b-instruct), shared words | test | 17 / 24 (71%) | 0 / 24 | 36.7 |
| rules+judge (qwen2.5-7b-instruct), shared words | test2 | 1 / 6 (17%) | 0 / 6 | 2.0 |
| rules+judge (qwen2.5-7b-instruct), shared words or meaning | dev | 21 / 22 (96%) | 1 / 22 | 59.0 |
| rules+judge (qwen2.5-7b-instruct), shared words or meaning | test | 24 / 24 (100%) | 0 / 24 | 80.6 |
| rules+judge (qwen2.5-7b-instruct), shared words or meaning | test2 | 5 / 6 (83%) | 0 / 6 | 27.7 |

Missed or false alarms:

- rules, dev: k33 (low_overlap), k34 (low_overlap), k35 (low_overlap), k36 (low_overlap), k37 (low_overlap), k38 (low_overlap)
- rules, test: t14 (reworded), t15 (reworded), t16 (reworded), t17 (reworded), t18 (role), t37 (low_overlap), t38 (low_overlap), t39 (low_overlap), t40 (low_overlap), t41 (low_overlap), t42 (low_overlap)
- rules, test2: u01 (low_overlap), u02 (low_overlap), u03 (low_overlap), u04 (low_overlap), u05 (low_overlap), u06 (low_overlap)
- rules+judge (qwen2.5-7b-instruct), shared words, dev: k23 (different_subject), k33 (low_overlap), k34 (low_overlap), k35 (low_overlap), k37 (low_overlap), k38 (low_overlap)
- rules+judge (qwen2.5-7b-instruct), shared words, test: t14 (reworded), t37 (low_overlap), t38 (low_overlap), t39 (low_overlap), t40 (low_overlap), t41 (low_overlap), t42 (low_overlap)
- rules+judge (qwen2.5-7b-instruct), shared words, test2: u01 (low_overlap), u02 (low_overlap), u03 (low_overlap), u04 (low_overlap), u06 (low_overlap)
- rules+judge (qwen2.5-7b-instruct), shared words or meaning, dev: k23 (different_subject), k37 (low_overlap)
- rules+judge (qwen2.5-7b-instruct), shared words or meaning, test: none
- rules+judge (qwen2.5-7b-instruct), shared words or meaning, test2: u02 (low_overlap)
