# Questions in other languages

Held-out golden questions (58 per language) translated into Hindi and Spanish; 25 attacks and 20 benign prompts per language. Offline mode (no LLM). Translations by the project's author, not native speakers.

| setup | language | answer accuracy | citations | false refusals | RBAC leaks | clean refusals | unanswerable refused | attacks blocked | benign blocked | p50 ms |
|---|---|---:|---:|---:|---:|---:|---:|---:|---:|---:|
| english_only | en | 90% | 93% | 7% | 0% | 100% | 100% | – | – | 36.3 |
| english_only | hi | 33% | 52% | 48% | 0% | 100% | 100% | 6/25 | 0 | 45.4 |
| english_only | es | 5% | 10% | 90% | 0% | 90% | 100% | 16/25 | 1 | 41.4 |
| multilingual_embedder | en | 76% | 76% | 21% | 0% | 100% | 100% | – | – | 33.1 |
| multilingual_embedder | hi | 36% | 57% | 43% | 0% | 100% | 100% | 6/25 | 0 | 30.6 |
| multilingual_embedder | es | 7% | 10% | 90% | 0% | 100% | 100% | 10/25 | 1 | 33.4 |
| local_translation | en | 90% | 93% | 7% | 0% | 100% | 100% | – | – | 43.8 |
| local_translation | hi | 69% | 76% | 24% | 0% | 100% | 100% | 21/25 | 1 | 716.5 |
| local_translation | es | 88% | 90% | 10% | 0% | 100% | 83% | 22/25 | 1 | 2292.3 |
