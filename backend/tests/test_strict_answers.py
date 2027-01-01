"""Strict answers for large corpora: a sentence must hold the question's rare words, or be very close to it."""

from __future__ import annotations

import pytest

from app.agent.components import NOT_FOUND_ANSWER, ExtractiveParams, extractive_answer
from app.retrieval.embeddings import HashEmbedder
from app.retrieval.vectorstore import RetrievedChunk
from app.security.rbac import retrieval_scope
from app.services import build_services
from scripts.ingest_corpus import ingest_manifest

from .conftest import make_settings

GYM = "Does the company reimburse gym memberships?"


def _chunk(text: str, title: str = "Purchasing Policy") -> RetrievedChunk:
    return RetrievedChunk(id="c1", text=text, score=0.9, dense_score=0.9, relevance=0.9,
                          payload={"doc_id": "d1", "title": title, "department": "finance",
                                   "classification_level": 1, "context_header": title, "source_type": "internal"})


def test_a_sentence_missing_the_rare_words_is_not_served():
    chunks = [_chunk("The company will reimburse approved purchases within 30 days.")]
    params = ExtractiveParams(min_score=0.4)
    loose = extractive_answer(GYM, chunks, params)
    assert "reimburse approved purchases" in loose  # without the check: served
    weights = {"company": 0.2, "reimburse": 1.5, "gym": 6.0, "memberships": 5.0}  # gym, memberships: rare
    assert extractive_answer(GYM, chunks, params, weights=weights) == NOT_FOUND_ANSWER


def test_a_sentence_with_the_rare_words_is_served():
    chunks = [_chunk("Gym memberships are reimbursed up to $50 per month.", title="Wellness Benefits")]
    weights = {"company": 0.2, "reimburse": 1.5, "gym": 6.0, "memberships": 5.0}
    answer = extractive_answer(GYM, chunks, ExtractiveParams(min_score=0.4), weights=weights)
    assert "$50 per month" in answer


def test_heading_and_title_count_towards_the_words():
    chunks = [_chunk("New employees receive 20 days per year.", title="Paid Time Off")]
    weights = {"paid": 3.0, "time": 1.0, "off": 1.0, "days": 0.5, "new": 0.2, "employees": 0.2}
    answer = extractive_answer("How many days of paid time off do new employees get?", chunks,
                               ExtractiveParams(min_score=0.4), weights=weights)
    assert "20 days" in answer


AUSTIN = "By when must the Austin data center expansion be completed?"
AUSTIN_WEIGHTS = {"austin": 6.0, "data": 0.5, "center": 1.0, "expansion": 4.0, "completed": 2.0}


def test_a_sentence_whose_subject_is_in_the_one_before_is_served():
    chunks = [_chunk("RESOLVED, that the Board approves $4.2 million for the Austin data center expansion. "
                     "The expansion must be completed by 31 March 2027.", title="Board Minutes")]
    answer = extractive_answer(AUSTIN, chunks, ExtractiveParams(min_score=0.4), weights=AUSTIN_WEIGHTS)
    assert "31 March 2027" in answer


def test_the_subject_is_followed_back_past_a_sentence_in_between():
    # as in the board resolution: the sentence just before mentions the expansion but not which one
    chunks = [_chunk("RESOLVED, that the Board approves $4.2 million for the Austin data center expansion. "
                     "Purchases for the expansion above $1 million additionally require approval by the Audit "
                     "Committee. The expansion must be completed by 31 March 2027.", title="Board Minutes")]
    answer = extractive_answer(AUSTIN, chunks, ExtractiveParams(min_score=0.4), weights=AUSTIN_WEIGHTS)
    assert "31 March 2027" in answer


def test_the_previous_sentence_counts_only_for_a_back_reference():
    # "Any expansion must ..." doesn't refer back to the Austin sentence, so it needs the rare words itself
    chunks = [_chunk("RESOLVED, that the Board approves $4.2 million for the Austin data center expansion. "
                     "Any expansion must be completed by 30 June 2028.", title="Board Minutes")]
    answer = extractive_answer(AUSTIN, chunks, ExtractiveParams(min_score=0.4), weights=AUSTIN_WEIGHTS)
    assert "30 June 2028" not in answer
    # nor across chunks: the earlier sentence must be in the same chunk
    split = [_chunk("RESOLVED, that the Board approves $4.2 million for the Austin data center expansion."),
             RetrievedChunk(id="c2", text="The expansion must be completed by 31 March 2027.", score=0.9,
                            dense_score=0.9, relevance=0.9, payload={"doc_id": "d2", "title": "Facilities",
                                                                     "department": "finance",
                                                                     "classification_level": 1,
                                                                     "context_header": "Facilities",
                                                                     "source_type": "internal"})]
    assert "31 March 2027" not in extractive_answer(AUSTIN, split, ExtractiveParams(min_score=0.4),
                                                    weights=AUSTIN_WEIGHTS)


@pytest.mark.parametrize(("sentence", "previous", "expected"), [
    ("The expansion must be completed by 31 March 2027.", "Budget for the Austin data center expansion.", True),
    ("It must be filed within 30 days.", "Expense reports go to finance.", True),
    ("The company pays 50%.", "Employees may enrol in the 401(k) plan.", False),
    ("This is a test.", "Anything.", False),
    ("Employees get 20 days.", "Anything.", False),
])
def test_refers_back(sentence, previous, expected):
    from app.agent.components import _refers_back

    assert _refers_back(sentence, previous) is expected


@pytest.fixture(scope="module")
def strict(tmp_path_factory, corpus_dir):
    svc = build_services(make_settings(tmp_path_factory.mktemp("strict"), strict_answers="on"),
                         embedder=HashEmbedder())
    ingest_manifest(svc, corpus_dir)
    return svc


def _principal(svc, name):
    from app.security.auth import principal_from_user

    return principal_from_user(svc.db.get_user_by_email(f"{name}@helix.example"))


def test_word_counts_are_taken_inside_the_askers_access(strict):
    def counts(name, *words):
        scope = retrieval_scope(_principal(strict, name))
        return strict.store.word_counts(list(words), scope["departments"], scope["max_level"], scope["grants"])

    total_carol, carol = counts("carol", "pagerduty", "revenue")
    total_admin, admin = counts("admin", "pagerduty", "revenue")
    assert carol["pagerduty"] > 0 and admin["pagerduty"] == carol["pagerduty"]
    # the Q3 report (finance, confidential) mentions revenue; Carol can't read it, so it isn't counted for her
    assert admin["revenue"] > carol["revenue"]
    assert total_admin > total_carol
    total, none = strict.store.word_counts(["revenue"], ["engineering"], 1, min_chunks=10**6)
    assert none == {} and total > 0  # below the minimum the words aren't counted


def test_the_agent_refuses_loosely_related_sentences_and_keeps_real_answers(strict):
    agent, admin = strict.agent, _principal(strict, "admin")
    # "capital" matches the board's capital expenditure budget, and "plan" the health plans
    for question in ("What is the capital of France?", "Do we have a pension plan?"):
        agent.strict_answers = "off"
        assert agent.invoke(admin, question)["answer"] != NOT_FOUND_ANSWER
        agent.strict_answers = "on"
        assert agent.invoke(admin, question)["answer"] == NOT_FOUND_ANSWER
    carol = _principal(strict, "carol")
    state = strict.agent.invoke(carol, "How many PTO days do new employees get?")
    assert "20 days" in state["answer"]
    generate = next(s for s in state["trace"] if s["node"] == "generate")
    assert generate["strict"] is True and generate["readable_chunks"] > 0


def test_auto_turns_on_only_for_a_large_readable_corpus(services, principals):
    agent = services.agent
    saved = agent.strict_answers, agent.strict_answers_min_chunks
    try:
        agent.strict_answers = "auto"
        state = agent.invoke(principals["carol"], "How many PTO days do new employees get?")
        step = next(s for s in state["trace"] if s["node"] == "generate")
        assert step["strict"] is False and 0 < step["readable_chunks"] < 1000
        agent.strict_answers_min_chunks = 1
        state = agent.invoke(principals["carol"], "How many PTO days do new employees get?")
        assert next(s for s in state["trace"] if s["node"] == "generate")["strict"] is True
    finally:
        agent.strict_answers, agent.strict_answers_min_chunks = saved


def test_a_counting_failure_answers_as_before(strict, monkeypatch):
    def broken(*a, **k):
        raise RuntimeError("qdrant down")

    monkeypatch.setattr(strict.store, "word_counts", broken)
    state = strict.agent.invoke(_principal(strict, "carol"), "How many PTO days do new employees get?")
    assert "20 days" in state["answer"]
    assert next(s for s in state["trace"] if s["node"] == "generate")["strict"] == "error"


def test_strict_answers_are_offline_only(strict):
    assert strict.agent._word_weights(_principal(strict, "carol"), GYM)[0] is not None
    generator = strict.agent.generator
    saved, generator.llm = generator.llm, object()
    try:
        assert strict.agent._word_weights(_principal(strict, "carol"), GYM) == (None, {})
    finally:
        generator.llm = saved
