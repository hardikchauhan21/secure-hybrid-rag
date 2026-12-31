"""Download the OPUS-MT translation models (quantized ONNX) for the configured languages.

Each language needs ``Xenova/opus-mt-{lang}-en`` (questions) and, where answers are translated,
``Xenova/opus-mt-en-{lang}`` (answers): about 110 MB each. Models are Helsinki-NLP OPUS-MT (CC-BY-4.0), converted
to ONNX by Xenova. Files go to the Hugging Face cache (``HF_HOME``).

Usage::

    python -m scripts.download_translation_models            # the languages in TRANSLATION_LANGUAGES
    python -m scripts.download_translation_models --languages hi es fr
"""

from __future__ import annotations

import argparse
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from app.config import Settings

FILES = ("config.json", "tokenizer.json", "vocab.json", "onnx/encoder_model_quantized.onnx",
         "onnx/decoder_model_merged_quantized.onnx")


def download(repo: str) -> bool:
    from huggingface_hub import hf_hub_download

    try:
        for name in FILES:
            hf_hub_download(repo, name)
    except Exception as exc:  # a missing pair (not every language has both directions)
        print(f"  {repo}: not available ({type(exc).__name__}: {exc})")
        return False
    print(f"  {repo}: ok")
    return True


def main() -> None:
    settings = Settings()
    ap = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    ap.add_argument("--languages", nargs="+", default=settings.translation_languages)
    ap.add_argument("--answer-languages", nargs="*", default=None,
                    help="languages whose answers are translated (default: ANSWER_TRANSLATION_LANGUAGES)")
    args = ap.parse_args()
    answers = settings.answer_translation_languages if args.answer_languages is None else args.answer_languages
    ok = True
    for lang in args.languages:
        ok &= download(f"Xenova/opus-mt-{lang}-en")
        if lang in answers:
            ok &= download(f"Xenova/opus-mt-en-{lang}")
    sys.exit(0 if ok else 1)


if __name__ == "__main__":
    main()
