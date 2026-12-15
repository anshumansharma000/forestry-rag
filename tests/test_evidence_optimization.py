import json
from copy import deepcopy

import pytest

import prompts
import retrieval


def context(identifier=1, text="The fee is INR 100. Bamboo is exempt.", **overrides):
    return {"id": identifier, "document_id": "rules", "source": "rules.pdf", "section_heading": "Rule 1",
            "chunk_index": identifier, "text": text, "score": .9, "base_score": .9, "metadata": {}, **overrides}


def test_duplicates_are_not_reintroduced_to_fill_limit():
    first = context()
    duplicate = context(2)
    exception = context(3, "Provided that approval is required for bamboo.")
    assert retrieval.diversify_contexts([first, duplicate, exception], 3) == [first, exception]


@pytest.mark.parametrize("overrides", [
    {"text": "The fee is INR 1000. Bamboo is exempt."},
    {"text": "The fee is INR 100. Bamboo is not exempt."},
    {"document_id": "other"}, {"section_heading": "Rule 2"},
    {"metadata": {"effective_date": "2025-01-01"}}, {"source": "other.pdf"},
])
def test_legally_distinct_evidence_survives(overrides):
    assert len(retrieval.diversify_contexts([context(), context(2, **overrides)], 2)) == 2


def test_containment_preserves_whole_clause_and_requires_provenance():
    assert retrieval.evidence_contains(context(), context(2, "Bamboo is exempt."))
    assert not retrieval.evidence_contains(context(section_heading=None), context(2, section_heading=None))
    assert not retrieval.evidence_contains(context(text="Fee 1000"), context(2, "Fee 100"))


def test_source_cap_fallback_still_excludes_duplicates():
    assert len(retrieval.diversify_contexts([context(), context(2)], 3, max_per_source=1)) == 1


def test_neighbor_exception_wins_last_slot_without_displacing_anchor():
    anchor = context()

    class Repository:
        def neighbor_chunks(self, *_args, **_kwargs):
            return [{"id": i, "document_id": "rules", "source": "rules.pdf", "chunk_index": i,
                     "chunk_type": "rule", "section_heading": "Rule 1", "page_start": 1, "page_end": 1,
                     "metadata": {}, "content": text}
                    for i, text in [(0, "General introduction to the department."),
                                    (2, "Except bamboo, which remains fee-exempt but requires approval.")]]

    selected = retrieval.expand_neighbors([anchor], [], Repository(), 2, enabled=True)
    assert selected[0] is anchor
    assert selected[1]["id"] == 2


@pytest.mark.parametrize("question, keyword_query, direct_text, related_text", [
    (
        "If a project has got stage 2 approval during 1996, and the user agency has changed during 2026 as per approval of MoEFCC, "
        "will the new user agency be liable to pay NPV",
        "user agency npv changed",
        "NPV rules apply to a change of user agency.",
        "For a change of user agency, NPV must be recovered irrespective of the original approval date.",
    ),
    (
        "A forest diversion project got stage 2 approval in the year 1996, in the year 2026 the user agency changed as per approval of "
        "Govt of India. Will the new user agency pay NPV",
        "user agency npv changed",
        "NPV rules apply to a change of user agency.",
        "For a change of user agency, NPV must be recovered irrespective of the original approval date.",
    ),
    (
        "The renewal of the concession was approved in 2025. Does the concession renewal affect the GST exemption?",
        "concession renewal gst approved",
        "The GST exemption applies when the concession renewal was approved.",
        "The concession renewal must have been approved for the GST exemption to apply.",
    ),
    (
        "Do wetlands require a restoration plan, and can projects claim a seasonal exemption?",
        "projects claim seasonal exemption",
        "Projects can claim a seasonal exemption under the wetlands rules.",
        "Wetlands require a restoration plan except in the seasonal exemption period.",
    ),
    (
        "What is the renewal deadline for a transit permit, and is a late filing penalty waived?",
        "late filing penalty waived",
        "A late filing penalty can be waived in limited circumstances.",
        "The renewal deadline for a transit permit applies unless a late filing extension was granted.",
    ),
])
def test_lexical_branch_keeps_related_evidence(monkeypatch, question, keyword_query, direct_text, related_text):
    def row(identifier, text, document, index=0):
        return {
            "id": identifier, "document_id": document, "source": document, "chunk_index": index,
            "chunk_type": "rule", "section_heading": "Conditions", "page_start": 1, "page_end": 1,
            "content": text, "metadata": {}, "similarity": 0.8,
        }

    summary = row("summary", "Consult the applicable guidance for conditions.", "summary.pdf")
    handbook = row("anchor", "The applicant must satisfy the original conditions.", "handbook.pdf", 97)
    provision = row("neighbor", related_text, "handbook.pdf", 96)
    direct = row("direct", direct_text, "primary.pdf")
    searches = []

    class Repository:
        def match_chunks(self, *_args):
            return [summary, handbook]

        def match_chunks_lexical(self, query, limit):
            assert limit == 8
            searches.append(query)
            return [direct] if query == keyword_query else []

        def neighbor_chunks(self, document, index, **_kwargs):
            return [provision] if (document, index) == ("handbook.pdf", 97) else []

    monkeypatch.setattr(retrieval, "embed_query", lambda _text: [1.0])
    monkeypatch.setattr(retrieval, "extract_legal_identifiers", lambda _text: [])
    def plan(prompt, _schema, **kwargs):
        assert json.loads(prompt) == {"question": question}
        assert kwargs["operation"] == "retrieval_queries"
        return {"queries": [keyword_query]}

    monkeypatch.setattr(retrieval.gemini_client, "generate_structured", plan)
    selected = retrieval.retrieve(question, top_k=3, repository=Repository())
    assert searches[0] == keyword_query
    assert len(searches) <= 2
    assert any(chunk["id"] == "direct" for chunk in selected)
    assert any(chunk["id"] == "neighbor" and chunk["evidence_role"] == "neighbor" for chunk in selected)


def test_main_question_lexical_hits_keep_priority_over_context_scores(monkeypatch):
    class Repository:
        def match_chunks_lexical(self, query, limit):
            if query == "license renewal deadline":
                return [
                    {"id": "rule", "content": "Renewal deadline.", "similarity": 0.01},
                    {"id": "exception", "content": "Renewal exception.", "similarity": 0.008},
                ]
            return [{"id": "background", "content": "Application approved.", "similarity": 0.8}]

    monkeypatch.setattr(
        retrieval.gemini_client, "generate_structured",
        lambda *_args, **_kwargs: {"queries": ["license renewal deadline", "application approved"]},
    )
    evidence = retrieval.lexical_evidence("The application was approved last year. What is the license renewal deadline?", Repository())
    assert [row["id"] for row in evidence] == ["rule", "exception", "background"]


def test_query_planner_rejects_an_invented_reference_and_duplicate_queries(monkeypatch):
    monkeypatch.setattr(
        retrieval.gemini_client, "generate_structured",
        lambda *_args, **_kwargs: {"queries": ["rule 2025 renewal", "permit renewal"]},
    )
    assert retrieval.lexical_queries("When must a permit be renewed?") == ["permit renewal"]
    monkeypatch.setattr(
        retrieval.gemini_client, "generate_structured",
        lambda *_args, **_kwargs: {"queries": ["permit renewal", "PERMIT RENEWAL"]},
    )
    assert retrieval.lexical_queries("When must a permit be renewed?") == ["permit renewal"]


def test_query_planner_failure_preserves_hybrid_path(monkeypatch):
    from errors import AppError, ErrorCode

    def fail(*_args, **_kwargs):
        raise AppError("Planner unavailable", code=ErrorCode.UPSTREAM_ERROR)

    monkeypatch.setattr(retrieval.gemini_client, "generate_structured", fail)
    assert retrieval.lexical_queries("When must a permit be renewed?") == []


def amendment():
    return context(text="Effective from 2024-01-01. This amendment sets the fee at INR 100.",
                   metadata={"effective_date": "2024-01-01", "amendment_references": ["Amends Rule 1"]})


def test_narrow_dated_amendment_uses_flash_medium(monkeypatch):
    assert prompts.answer_generation_operation("What is the fee in this amendment?", [amendment()]) == "answer_complex"
    monkeypatch.setenv("RAG_SELECTIVE_REASONING", "false")
    assert prompts.answer_generation_operation("What is the fee in this amendment?", [amendment()]) == "answer_complex_high"


@pytest.mark.parametrize("question", [
    "What is the fee after the amendment?", "What is the fee as of 2020?",
    "What is the current fee?", "Explain the conflicting fee schedules", "Which rule is in force?",
])
def test_temporal_reconciliation_keeps_high_reasoning(question):
    assert prompts.answer_generation_operation(question, [amendment()]) == "answer_complex_high"


def test_unknown_future_multiple_or_conflicting_evidence_keeps_high():
    original = amendment()
    for metadata in [{}, {"effective_date": "2099-01-01"},
                     {"effective_date": "2024-01-01", "amendment_references": ["Amends A", "Amends B"]}]:
        changed = deepcopy(original)
        changed["metadata"] = {"temporal_metadata_version": 1, "amendment_references": ["Amends A"], **metadata}
        assert prompts.answer_generation_operation("What is the fee?", [changed]) == "answer_complex_high"
    assert prompts.answer_generation_operation("What is the fee?", [original, context(2)]) == "answer_complex_high"
    assert prompts.answer_generation_operation("What is the fee?", [original], {"conflicts": ["Ambiguous rate"]}) == "answer_complex_high"


def test_repair_is_accepted_but_contradictory_approval_is_not():
    corrected = "Bamboo is fee-exempt but needs approval [1]."
    assert prompts.accepted_verification({"supported": True, "unchanged": False, "issues": ["Missing condition"],
                                         "answer": corrected}, "Bamboo is exempt [1].", compact=True) == corrected
    assert prompts.accepted_verification({"supported": True, "unchanged": True, "issues": ["Wrong fee"],
                                         "answer": ""}, "Fee 200 [1].", compact=True) is None
