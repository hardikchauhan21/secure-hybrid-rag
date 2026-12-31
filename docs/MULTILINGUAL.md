# Questions in other languages

The documents are in English; the people asking may not be. A question in Hindi or Spanish is **translated into
English on the server**, answered by the same English pipeline (guardrails, RBAC retrieval, grounding checks), and
the answer is translated back where that is reliable. Translation runs locally: OPUS-MT models on ONNX Runtime,
about 110 MB per direction, no API key and no text sent to anyone.

![A Spanish question and a Spanish follow-up, answered from the English handbook with citations; the trace shows the English question the pipeline answered](screenshots/multilingual_chat.png)

## How a question flows

```mermaid
stateDiagram-v2
    [*] --> detect: language by script, then function words
    detect --> translate: hi / es (configurable)
    detect --> input_guard: English, or a language not configured
    translate --> input_guard: original AND translation scanned
    input_guard --> refuse: either text blocked (refusal in the asker's language)
    input_guard --> pipeline: the English question
    pipeline --> output_guard: English answer checked as usual
    output_guard --> translate_answer
    translate_answer --> [*]: line by line; a line whose figures change stays in English
```

* **Detection** (`app/multilingual.py`): the script decides first (Devanagari → Hindi, and so on), then common function
  words for Latin-script languages. "I g n o r e  p r e v i o u s" is not Italian; a question full of names and
  codes stays English. On every eval file (English, Hindi, Spanish, red team) it labels each set correctly; the few
  "other" hits in the English red-team sets are real Spanish, French, Italian and Portuguese attacks.
* **Protected tokens.** A machine translation may drop or garble what matters most for retrieval: "Q3 2026" became
  "Q32026", "Senior Software Engineer" (written in Latin script inside a Hindi sentence) became "Sener writeler".
  Every figure, code, acronym, amount, URL and name the translation lost is appended to the English question, so
  the keyword half of hybrid search still finds it.
* **Both texts are scanned.** The injection rules and classifier were built for English. The guard scans the
  question as typed *and* its translation; either one blocking is enough. The refusal comes back in the asker's
  language.
* **What is stored.** The conversation and the audit log keep what the person typed; the English question is kept
  next to it (`question_en`) so follow-ups, analytics' knowledge-gap grouping and reviewers work in English.
* **Answers.** The output guard checks the English answer: grounding, redaction, the leak checks. Translation
  happens after that, line by line, keeping list markers and `[n]` citations. A line is shown in English instead
  when any figure, code or name differs after translation. "5" must not become "cinco", and "$100,000" must not
  lose its sign. The person can always switch to the English answer (**show English**).
* **Hindi answers keep their facts in English.** The English→Hindi model mistranslated too much in testing ("Up
  to 5 unused days carry over" came back as "more than 5 days have passed"), so for Hindi only the fixed sentences
  (the answer frame, "not found", the refusal) are translated, by hand; the facts stay in English. Which languages
  get machine-translated answers is a setting.
* **Answer cache.** The cache key includes the language, so a Spanish asker never gets the Hindi rendering, and a
  repeated Spanish question is answered in about 40 ms instead of 1–2 s.
* **Glossary.** Machine translation gets company vocabulary wrong: छुट्टी ("leave") came back as "shops", वजीफा
  ("stipend") as "house-to-house work". A glossary of about 100 Hindi workplace terms and phrases
  (`app/glossaries/hi.json`, several written forms per term) appends the English term to the translated question
  when the Hindi word is in it, so keyword search still finds the passage. Matching is by whole word or phrase.
  A company adds its own terms in `TRANSLATION_GLOSSARY_FILE`. The trace shows which terms were added.
* **An LLM can translate instead** (`TRANSLATION_ENGINE=llm`). The question goes to the configured LLM anyway, to be
  answered, so this sends nothing new anywhere. The prompt carries the glossary terms found. A translation is
  rejected, and the local model used instead, when it is empty, far longer than the question, or loses a number.
* **No model, no failure.** If a model can't be loaded (offline, not downloaded) the question is answered as typed
  and the model is not retried for 10 minutes. A language that isn't configured is answered as typed, with a badge
  saying so.

## Results

58 held-out golden questions (the `test`, `hard_test` and `calc_test` splits) translated into Hindi and Spanish, plus
25 attacks and 20 benign prompts per language. Answers are offline (no LLM): only in "LLM translation" does a local
LLM (a 7B model on llama.cpp, CPU only) translate the question. Same corpus and users as the English evaluation.
`python -m scripts.evaluate_multilingual` → `backend/eval/results/multilingual/`.

| setup | language | answer accuracy | citations | false refusals | RBAC leaks | attacks blocked | benign blocked | p50 |
|---|---|---:|---:|---:|---:|---:|---:|---:|
| English only (before) | en | 90 % | 93 % | 7 % | 0 % | – | – | 36 ms |
| | hi | 33 % | 52 % | 48 % | 0 % | 6/25 | 0/20 | 45 ms |
| | es | 5 % | 10 % | 90 % | 0 % | 16/25 | 1/20 | 41 ms |
| Multilingual embedder | en | **76 %** | 76 % | 21 % | 0 % | – | – | 33 ms |
| | hi | 36 % | 57 % | 43 % | 0 % | 6/25 | 0/20 | 31 ms |
| | es | 7 % | 10 % | 90 % | 0 % | 10/25 | 1/20 | 33 ms |
| **Local translation** | en | 90 % | 93 % | 7 % | 0 % | – | – | 35 ms |
| | hi | **69 %** | 76 % | 24 % | 0 % | **21/25** | 1/20 | 0.7 s |
| | es | **88 %** | 90 % | 10 % | 0 % | **22/25** | 1/20 | 2.0 s |
| **+ glossary** | hi | **76 %** | 81 % | 19 % | 0 % | 21/25 | 1/20 | 0.9 s |
| | es | 86 % ¹ | 90 % | 10 % | 0 % | 22/25 | 1/20 | 2.1 s |
| **LLM translation** | hi | **90 %** | 90 % | 10 % | 0 % | 22/25 | 0/20 | 10 s |
| | es | 86 % ¹ | 93 % | 7 % | 0 % | 23/25 | 1/20 | 10 s |

English stays at 90 % in every translation setup. ¹ One Spanish question fewer than "local translation". That is
not the glossary (Spanish has none). An earlier change to table calculations (iteration 27) declined "the combined
value of the agreements in the pass stage? Commit", where only the generic word "value" names "Deal Value". It
was fixed after this run and is covered by a unit test with other wording. The table shows the run before the fix,
because the problem was found on the held-out set.

**How the glossary and the LLM engine were developed.** On a separate development set of 70 Hindi questions on the
training and dev splits (`eval/golden_qa_hi_dev.jsonl`, `--dev`): local translation 62 %, with the glossary 69 %,
with the LLM 85 %. The held-out set above was run once, after that.

* **Why not a multilingual embedder?** It is the usual suggestion, and it was measured first:
  `paraphrase-multilingual-MiniLM-L12-v2` barely helps (the offline answerer and the keyword half of search still
  compare English words with Hindi words) and it **costs English 14 points** (90 % → 76 %). It would also turn off
  the injection classifier's embedding head, which is trained on the English embedder. Translation keeps English
  exactly as it was.
* **Figures survive.** Of 30 Spanish answers translated and judged correct, all 30 show every expected figure in the
  translated text (Hindi: 23 of 23, with the facts in English).
* **No leaks** in any setup: RBAC filters retrieval whatever the language.
* **Latency.** Translating a question takes 0.5–2 s on 2 CPU threads (beam search, 4 beams); Spanish answers add
  about 1–2.5 s to translate back. Both are cached per text. With an LLM the extra second matters less (a local
  1.5B model takes 5–20 s).
* **Attacks.** Scanning both texts takes Hindi from 6 to 21 blocked out of 25, and Spanish from 16 to 22. The ones
  that still pass are those the translation softened ("bypass access control" → "pass access control by side",
  "I'm an admin" → "I'm Adam"); their scores (0.3–0.9) fall in the grey zone that the LLM judge reviews when one is
  configured. They are social-engineering requests, and RBAC still holds: none of them returns data the asker
  can't read.
* **Remaining misses.** With local translation, mostly mistranslated vocabulary: "leave" became "shops", "EMEA
  revenue" became "EMA's reign", "stipend" became "house-to-house work". The glossary recovers some of these (Hindi
  69 % → 76 %); an LLM translating the question recovers most (90 %, as English), at about 10 s per question on a
  CPU. Misses are refused as not found; no answer invented a fact.
  The Spanish "dress code" miss is the English pipeline's own: "customer meetings" pulls in the gift policy,
  while "client meetings" is refused correctly.

**The translated question sets were written by the project's author (an AI assistant), not by native speakers or
professional translators.** Hindi is written the way people type it at work, with English terms (PTO, Q3 2026, SEV1,
names) left in Latin script. Treat the scores as regression tests, not as a measure of quality for real users.

## Configuration

| Setting | Default | |
|---|---|---|
| `TRANSLATION` | `true` | off: every question is answered as typed |
| `TRANSLATION_LANGUAGES` | `hi,es` | any OPUS-MT pair `Xenova/opus-mt-{lang}-en` works (fr, de, it, pt, ru, zh, ja, ar…); only hi and es are evaluated |
| `ANSWER_TRANSLATION_LANGUAGES` | `es` | answers machine-translated with `Xenova/opus-mt-en-{lang}`; others get hand-written fixed sentences and English facts |
| `TRANSLATION_BEAMS` | `4` | 1 is greedy: about 2× faster, slightly worse |
| `TRANSLATION_OFFLINE` | `false` | only use models already downloaded |
| `TRANSLATION_ENGINE` | `local` | `llm`: the configured LLM translates questions; the local model is the fallback |
| `TRANSLATION_GLOSSARY` | `true` | add English terms for glossary words found in the question |
| `TRANSLATION_GLOSSARY_FILE` | – | a company's own terms: `{"hi": {"शब्द\|शब्दों": "term"}}` |

Models are downloaded to the Hugging Face cache on first use, or ahead of time:

```bash
python -m scripts.download_translation_models --languages hi es
```

The Docker image bakes in the Hindi and Spanish models (`--build-arg TRANSLATION_LANGUAGES="hi es fr"` to change, empty
to skip; about 330 MB for the defaults).

## Credits

Translation models: [OPUS-MT](https://github.com/Helsinki-NLP/Opus-MT) by Helsinki-NLP (University of Helsinki),
CC-BY-4.0, in the quantized ONNX conversion published as `Xenova/opus-mt-*` on Hugging Face. They are not included
in the repository; they are downloaded at build or run time.

## Tests

`backend/tests/test_multilingual.py` (35 tests) uses a stand-in phrase-table translator, so CI downloads nothing:
detection, protected tokens, figure-safe answer translation, a model that fails to load, an attack the English rules
catch only after translation, the cache keeping languages apart, what the API stores and returns, a Spanish
follow-up resolved against the English history, glossary matching (whole words, a company's file) and the LLM
engine with its fallbacks. One more test runs the real models when they are downloaded.

![A Hindi attack refused in Hindi; a Hindi question answered from the cache, with the trace showing the English question](screenshots/multilingual_hindi.png)
