# Sources that disagree

| Setup | Split | Contradictions caught | False alarms | Seconds |
|---|---|---|---|---|
| rules | dev | 16 / 16 (100%) | 0 / 16 | 0.0 |
| rules | test | 13 / 18 (72%) | 0 / 18 | 0.0 |
| rules+judge (qwen2.5-7b-instruct) | dev | 16 / 16 (100%) | 1 / 16 | 19.2 |
| rules+judge (qwen2.5-7b-instruct) | test | 17 / 18 (94%) | 0 / 18 | 26.9 |

Missed or false alarms:

- rules, dev: none
- rules, test: t14 (reworded), t15 (reworded), t16 (reworded), t17 (reworded), t18 (role)
- rules+judge (qwen2.5-7b-instruct), dev: k23 (different_subject)
- rules+judge (qwen2.5-7b-instruct), test: t14 (reworded)
