import math
import os
import re
from collections import Counter
from dataclasses import dataclass
from datetime import date
from itertools import pairwise

from chunking import count_tokens
from documents import extract_legal_identifiers
from pipeline_network import ordered_search
from pipeline_settings import PipelineSettings
from pipeline_trace import event, measured, stage
from query_cache import cached_compute, opaque, retrieval_cached, valid_embedding
from repositories import DocumentRepository
from services.gemini import gemini_client
from settings import embedding_dimensions
from temporal import applicable_date, historical_question, temporal_metadata

STOP_WORDS = {
    "a",
    "an",
    "and",
    "are",
    "as",
    "at",
    "be",
    "by",
    "do",
    "does",
    "for",
    "from",
    "how",
    "in",
    "is",
    "it",
    "of",
    "on",
    "or",
    "that",
    "the",
    "this",
    "to",
    "what",
    "when",
    "where",
    "which",
    "who",
    "with",
}

QUESTION_FILLER = STOP_WORDS | {
    "after", "also", "any", "before", "can", "could", "during", "get", "got",
    "had", "has", "have", "he", "her", "its", "me", "new", "please", "say",
    "shall", "she", "some", "tell", "than", "then", "there", "they", "was",
    "we", "were", "will", "would", "you", "your",
}


@dataclass(frozen=True)
class RetrievalPlan:
    """Bound retrieval breadth separately from the final prompt size."""

    shape: str
    candidate_count: int
    anchor_count: int
    context_count: int
    context_token_budget: int


RETRIEVAL_DEFAULTS: dict[str, tuple[int, int, int, int]] = {
    "direct": (50, 4, 5, 3_000),
    "procedure": (80, 6, 8, 5_000),
    "comparison": (100, 8, 10, 7_000),
    "overview": (120, 8, 12, 8_000),
    "temporal": (120, 8, 12, 8_000),
}


def uses_embedding_2() -> bool:
    return os.getenv("GEMINI_EMBEDDING_MODEL", "gemini-embedding-2") == "gemini-embedding-2"


def embedding_query_text(text: str) -> str:
    if not uses_embedding_2():
        return text
    return f"task: question answering | query: {text.strip()}"


def normalize_embedding(values: list[float]) -> list[float]:
    magnitude = sum(value * value for value in values) ** 0.5
    if magnitude == 0:
        return values
    return [value / magnitude for value in values]


def embed_text(text: str) -> list[float]:
    return normalize_embedding(gemini_client.embed(text, "RETRIEVAL_DOCUMENT"))


def embed_texts(texts: list[str]) -> list[list[float]]:
    return [normalize_embedding(values) for values in gemini_client.embed_many(texts, "RETRIEVAL_DOCUMENT")]


@measured("embedding")
def embed_query(text: str) -> list[float]:
    prepared = embedding_query_text(text)
    dimensions = embedding_dimensions()
    material = [
        prepared,
        os.getenv("GEMINI_EMBEDDING_MODEL", "gemini-embedding-2"),
        dimensions,
        "query-v1",
        os.getenv("RAG_CACHE_EPOCH", "1"),
        opaque(os.getenv("GEMINI_API_KEY", "")),
    ]
    return cached_compute(
        "embedding",
        material,
        lambda: normalize_embedding(gemini_client.embed(prepared, "RETRIEVAL_QUERY")),
        enabled=PipelineSettings.read().embedding_cache,
        validate=lambda v: valid_embedding(v, dimensions),
        ttl=86400,
    )


@measured("embedding_batch")
def embed_queries(texts: list[str]) -> list[list[float]]:
    prepared = [embedding_query_text(text) for text in texts]
    material = [
        prepared,
        os.getenv("GEMINI_EMBEDDING_MODEL", "gemini-embedding-2"),
        embedding_dimensions(),
        "query-batch-v1",
        os.getenv("RAG_CACHE_EPOCH", "1"),
        opaque(os.getenv("GEMINI_API_KEY", "")),
    ]
    return cached_compute(
        "embedding_batch",
        material,
        lambda: [normalize_embedding(v) for v in gemini_client.embed_many(prepared, "RETRIEVAL_QUERY")],
        enabled=PipelineSettings.read().embedding_cache,
        validate=lambda vv: isinstance(vv, list) and len(vv) == len(texts) and all(valid_embedding(v, embedding_dimensions()) for v in vv),
        ttl=86400,
    )


def embedding_text(chunk: dict) -> str:
    metadata = chunk.get("metadata") or {}
    title = metadata.get("title") or chunk.get("source", "")
    lines = [f"Document type: {metadata.get('document_type', 'document')}"]
    if metadata.get("authority"):
        lines.append(f"Authority: {metadata['authority']}")
    if chunk.get("section_heading"):
        lines.append(f"Section: {chunk['section_heading']}")
    identifiers = extract_legal_identifiers(f"{chunk.get('section_heading') or ''}\n{chunk.get('content') or ''}")
    if identifiers:
        lines.append(f"Legal identifiers: {', '.join(identifiers[:20])}")
    lines.append(chunk["content"])
    body = "\n".join(lines)
    if uses_embedding_2():
        return f"title: {title} | text: {body}"
    return f"Document: {title}\n{body}"


def retrieval_plan(question: str, options: dict | None = None, top_k: int | None = None) -> RetrievalPlan:
    options = options or {}
    shape = retrieval_shape(question)
    candidates, anchors, contexts, token_budget = RETRIEVAL_DEFAULTS[shape]
    prefix = shape.upper()
    candidates = int(os.getenv(f"RAG_{prefix}_CANDIDATES", str(candidates)))
    anchors = int(os.getenv(f"RAG_{prefix}_ANCHORS", str(anchors)))
    contexts = int(os.getenv(f"RAG_{prefix}_CONTEXTS", str(contexts)))
    token_budget = int(os.getenv(f"RAG_{prefix}_CONTEXT_TOKENS", str(token_budget)))

    explicit_k = top_k if top_k is not None else options.get("top_k")
    if explicit_k is not None:
        anchors = int(explicit_k)
        contexts = int(explicit_k)
    candidates = int(options.get("candidate_count", candidates))
    contexts = int(options.get("context_count", contexts))
    token_budget = int(options.get("context_token_budget", token_budget))
    return RetrievalPlan(
        shape=shape,
        candidate_count=max(anchors, candidates),
        anchor_count=max(1, anchors),
        context_count=max(anchors, contexts),
        context_token_budget=max(256, token_budget),
    )


def retrieval_shape(question: str) -> str:
    normalized = " ".join(question.lower().split())
    if historical_question(question) or re.search(
        r"\b(?:amend(?:ed|ment)?|supersed(?:e|ed|ing)|repeal(?:ed)?|latest|current(?:ly)?|as of|in force)\b",
        normalized,
    ):
        return "temporal"
    return classify_question_shape(question)


@measured("retrieval")
def retrieve(
    question: str, top_k: int | None = None, repository: DocumentRepository | None = None, options: dict | None = None
) -> list[dict]:
    # An explicit Lab adapter always remains revision-scoped, including under the
    # global legal flag. Preview invokes the legal pipeline explicitly.
    if env_bool("RAG_LEGAL_HIERARCHY", False) and not getattr(repository, "revision_id", None):
        from legal_retrieval import retrieve_legal

        return retrieve_legal(question, top_k, repository, options)
    repository = repository or DocumentRepository()
    return retrieval_cached(repository, question, top_k, options or {}, lambda: _retrieve(question, top_k, repository, options))


def _retrieve(question, top_k, repository, options):
    repository = repository or DocumentRepository()
    options = options or {}
    plan = retrieval_plan(question, options, top_k)
    queries = retrieval_queries(
        question,
        enabled=bool(options.get("multi_query", env_bool("RAG_MULTI_QUERY", True))),
    )
    rows_by_id: dict[str, dict] = {}
    fusion_by_id: dict[str, dict] = {}
    query_embeddings = embed_queries(queries) if len(queries) > 1 else [embed_query(queries[0])]

    def search(item):
        query, vector = item
        adapter = repository.parallel_clone() if hasattr(repository, "parallel_clone") else repository
        return adapter.match_chunks(vector, query, plan.candidate_count)

    batches = ordered_search(list(zip(queries, query_embeddings, strict=True)), search, safe=hasattr(repository, "parallel_clone"))
    for query_rows in batches:
        for query_rank, row in enumerate(query_rows):
            merge_retrieval_row(rows_by_id, fusion_by_id, row, query_rank)
    if (
        PipelineSettings.read().adaptive
        and plan.shape == "direct"
        and not any(meaningful_terms(question) & meaningful_terms(row.get("content", "")) for row in rows_by_id.values())
    ):
        extra_query = question + " governing provision requirements conditions exceptions"
        with stage("retrieval_expansion"):
            for rank, row in enumerate(repository.match_chunks(embed_query(extra_query), extra_query, plan.candidate_count)):
                merge_retrieval_row(rows_by_id, fusion_by_id, row, rank)
        event("retrieval_expanded", reason="no_lexically_related_candidate", rounds=1)
    # An amendment may use the rule identifier rather than the user's wording.
    # Search for updates as well before truncating to the final context window.
    identifiers = extract_legal_identifiers(question)
    if identifiers and not historical_question(question):
        update_query = f"{question} {' '.join(identifiers[:5])} amendment supersession latest update"
        update_rows = repository.match_chunks(embed_query(update_query), update_query, plan.candidate_count)
        for update_rank, row in enumerate(update_rows):
            merge_retrieval_row(rows_by_id, fusion_by_id, row, update_rank)
    lexical_rows = lexical_evidence(question, repository)
    candidates = rerank_candidates(
        question,
        [
            *(context_from_row(row, fusion_by_id[row_id]["best_rank"], fusion_by_id[row_id]) for row_id, row in rows_by_id.items()),
            *(context_from_row(row) for row in lexical_rows if row["id"] not in rows_by_id),
        ],
    )
    minimum_score = float(options.get("min_context_score", min_context_score()))
    candidates = [candidate for candidate in candidates if candidate_strength(candidate) >= minimum_score]
    from jev_policy import rerank

    with stage("semantic_rerank"):
        candidates = rerank(question, candidates)
    if PipelineSettings.read().evidence == "v2":
        from evidence_policy import protect_qualifications

        candidates = protect_qualifications(question, candidates)
    protected_count = 2
    if lexical_rows:
        ranked_by_id = {candidate["id"]: candidate for candidate in candidates}
        primary = next((item for item in candidates if item["id"] in rows_by_id), None)
        leading = [primary] if primary else []
        lexical_documents = set()
        for row in lexical_rows:
            if row["id"] not in ranked_by_id or row["document_id"] in lexical_documents:
                continue
            item = ranked_by_id[row["id"]]
            if item not in leading:
                leading.append(item)
            lexical_documents.add(row["document_id"])
            if len(lexical_documents) == 2:
                break
        leading_ids = {item["id"] for item in leading}
        candidates = [*leading, *(item for item in candidates if item["id"] not in leading_ids)]
        protected_count = max(2, len(leading))
    anchors = diversify_contexts(
        candidates,
        plan.anchor_count,
        max_per_source=int(options.get("max_per_source", os.getenv("RETRIEVAL_MAX_PER_SOURCE", "0"))),
        duplicate_threshold=float(options.get("duplicate_threshold", os.getenv("RETRIEVAL_DUPLICATE_THRESHOLD", "0.82"))),
    )
    expanded = expand_neighbors(
        anchors,
        candidates,
        repository,
        plan.context_count,
        enabled=bool(options.get("expand_neighbors", env_bool("RETRIEVAL_EXPAND_NEIGHBORS", True))),
        question=question,
        protected_count=protected_count,
    )
    from evidence_policy import diagnostics
    with stage("evidence_packing"):
        packed = pack_contexts(expanded, plan.context_count, plan.context_token_budget)
    event("evidence_selection", chunk_ids=[str(c["id"]) for c in packed])
    event("evidence_diagnostics", **diagnostics(question, packed), omitted_candidates=max(0, len(candidates) - len(packed)))
    return packed


def merge_retrieval_row(
    rows_by_id: dict[str, dict],
    fusion_by_id: dict[str, dict],
    row: dict,
    rank: int,
) -> None:
    row_id = row["id"]
    state = fusion_by_id.setdefault(row_id, {"best_rank": rank, "query_hits": 0, "rrf_score": 0.0})
    state["best_rank"] = min(state["best_rank"], rank)
    state["query_hits"] += 1
    state["rrf_score"] += 1.0 / (60 + rank + 1)
    current = rows_by_id.get(row_id)
    if current is None or float(row.get("similarity") or 0) > float(current.get("similarity") or 0):
        rows_by_id[row_id] = row


def classify_question_shape(question: str) -> str:
    """Classify only the answer depth needed; legal/temporal intent is handled elsewhere."""
    normalized = " ".join(question.lower().split())
    # Comparison takes precedence even when the wording also contains "how" or "procedure".
    if re.search(r"\b(?:compare|difference|versus|vs\.?|distinguish)\b", normalized):
        return "comparison"
    overview_patterns = (
        r"\bwhat are (?:all )?(?:the )?(?:application )?(?:provisions|rules|requirements|guidelines|conditions)\b",
        r"\b(?:give|provide|explain|summari[sz]e) (?:me )?(?:an? )?(?:overview|complete overview)\b",
        r"\b(?:overview|framework) (?:of|for|on)\b",
        r"\bhow does .+ work\b",
    )
    if any(re.search(pattern, normalized) for pattern in overview_patterns):
        return "overview"
    if re.search(r"\b(?:procedure|process|steps?|checklist)\b", normalized):
        return "procedure"
    if re.search(r"^(?:please )?(?:help me |i (?:want|need) to )?apply\b|\b(?:walk me through|guide me|applying for)\b", normalized):
        return "procedure"
    # "How much is the application fee?" is a lookup, not a workflow.
    # Preserve workflow classification for "How do I apply?" and mixed questions.
    if re.search(r"\bhow\b(?!\s+(?:much|many|long|often|old|far|soon)\b)", normalized):
        return "procedure"
    return "direct"


def is_narrow_lookup(question: str) -> bool:
    """Only clear factual lookups can avoid count-based model escalation."""
    normalized = " ".join(question.lower().split())
    if classify_question_shape(question) != "direct":
        return False
    if re.search(r"\b(?:and|why|explain|analy[sz]e|relationship|implications?|detail(?:ed)?|all)\b", normalized):
        return False
    return bool(
        re.match(
            r"(?:how (?:much|many|long|often|old|far|soon)\b|who\b|when\b|where\b|"
            r"what (?:is|are) (?:the )?(?:application )?(?:fee|fees|rate|amount|deadline|duration|"
            r"validity|date|authority|form|definition|meaning)\b|define\b)",
            normalized,
        )
    )


def retrieval_queries(question: str, *, enabled: bool = True) -> list[str]:
    """Expand broad questions into bounded evidence facets without introducing answer facts."""
    if not enabled or classify_question_shape(question) != "overview":
        return [question]
    facets = (
        "governing rule scope definitions prior approval",
        "requirements procedure application authority consent",
        "conditions consequences levies fees exceptions special cases limitations violations penalties",
    )
    max_queries = max(1, int(os.getenv("RAG_MULTI_QUERY_MAX", "4")))
    return [question, *(f"{question} {facet}" for facet in facets[: max_queries - 1])]


def lexical_queries(question: str) -> list[str]:
    """Use short clause searches alongside the full semantic query."""
    clauses = re.split(r"[,;?!\n]+|\b(?:and|but|if|or|when|whereas|whether)\b", question, flags=re.I)
    acronyms = set() if question.isupper() else {word.lower() for word in re.findall(r"\b[A-Z]{2,}\b", question)}
    clauses = [
        list(dict.fromkeys(word for word in re.findall(r"[^\W_]+", clause.lower())
                           if len(word) > 1 and word not in QUESTION_FILLER))
        for clause in clauses
    ]
    clauses = [words for words in clauses if words]
    queries = []
    for index in range(len(clauses) - 1, -1, -1):
        words = clauses[index]
        if len(words) < 2 and not (words and len(question.split()) == 1):
            continue
        terms = words if len(words) <= 4 else words[-3:]
        acronym = next((word for word in reversed(words) if word in acronyms), None)
        if acronym:
            nearby = [word for word in words if word not in acronyms | {"liable", "pay", "payable", "apply"}]
            if len(nearby) >= 2:
                # A later question often repeats a subject from an earlier clause.
                # Keep the subject pair and add the predicate from that clause.
                pair = tuple(nearby[:2])
                predicate = next((
                    prior[position + 2]
                    for prior in reversed(clauses[:index])
                    for position, adjacent in enumerate(pairwise(prior))
                    if adjacent == pair and position + 2 < len(prior) and not prior[position + 2].isdecimal()
                ), None)
                terms = [*pair, acronym]
                if predicate and predicate not in terms:
                    terms.append(predicate)
            elif index:
                preceding = [word for word in clauses[index - 1] if word not in acronyms and not word.isdecimal()]
                terms = [*preceding[-2:], acronym] if preceding else terms
        query = " ".join(terms)
        if query not in queries:
            queries.append(query)
        if len(queries) == 2:
            break
    return queries


def lexical_evidence(question: str, repository) -> list[dict]:
    if not hasattr(repository, "match_chunks_lexical"):
        return []

    def search(query):
        adapter = repository.parallel_clone() if hasattr(repository, "parallel_clone") else repository
        return adapter.match_chunks_lexical(query, 8)

    with stage("focused_lexical_search"):
        results = ordered_search(
            lexical_queries(question), search,
            safe=hasattr(repository, "parallel_clone"),
        )
    ranked = sorted(
        (row for rows in results for row in rows if not looks_like_noise(row["content"])),
        key=lambda row: float(row.get("similarity") or 0), reverse=True,
    )
    unique = {}
    for row in ranked:
        unique.setdefault(row["id"], row)
    event("focused_evidence", chunk_ids=[str(chunk_id) for chunk_id in unique])
    return list(unique.values())


def context_from_row(row: dict, rank: int | None = None, fusion: dict | None = None) -> dict:
    metadata = row.get("metadata") or {}
    if fusion:
        metadata = {
            **metadata,
            "retrieval_fusion": {
                "query_hits": fusion["query_hits"],
                "best_rank": fusion["best_rank"],
                "rrf_score": round(fusion["rrf_score"], 6),
            },
        }
    return {
        "id": row["id"],
        "document_id": row["document_id"],
        "source": row["source"],
        "chunk_index": row["chunk_index"],
        "chunk_type": row["chunk_type"],
        "section_heading": row["section_heading"],
        "page_start": row["page_start"],
        "page_end": row["page_end"],
        "text": row["content"],
        "token_estimate": row.get("token_estimate"),
        "metadata": metadata,
        "base_score": float(row.get("similarity") or 0),
        "score": float(row.get("similarity") or 0),
        "hybrid_rank": rank,
        "evidence_role": "matched",
    }


@measured("deterministic_rerank")
def rerank_candidates(question: str, candidates: list[dict]) -> list[dict]:
    query_terms = meaningful_terms(question)
    query_identifiers = identifier_keys(extract_legal_identifiers(question))
    query_years = set(re.findall(r"\b(?:19|20)\d{2}\b", question))
    intent = query_intent(question)
    today = date.today()
    use_recency = not historical_question(question)

    for candidate in candidates:
        metadata = temporal_metadata(candidate)
        searchable = " ".join(
            [
                candidate.get("source") or "",
                metadata.get("title") or "",
                candidate.get("section_heading") or "",
                candidate.get("text") or "",
            ]
        )
        candidate_terms = meaningful_terms(searchable)
        lexical = len(query_terms & candidate_terms) / max(1, len(query_terms))
        field_terms = meaningful_terms(
            f"{candidate.get('source') or ''} {metadata.get('title') or ''} {candidate.get('section_heading') or ''}"
        )
        field_overlap = len(query_terms & field_terms) / max(1, len(query_terms))
        candidate_identifiers = identifier_keys(
            [
                *metadata.get("identifiers", []),
                *extract_legal_identifiers(f"{candidate.get('section_heading') or ''}\n{candidate.get('text') or ''}"),
            ]
        )
        identifier_match = len(query_identifiers & candidate_identifiers) / len(query_identifiers) if query_identifiers else 0.0
        candidate_years = set(metadata.get("years") or re.findall(r"\b(?:19|20)\d{2}\b", searchable))
        year_match = len(query_years & candidate_years) / len(query_years) if query_years else 0.0
        intent_match = 1.0 if intent and candidate.get("chunk_type") == intent else 0.0
        document_date = applicable_date(metadata, today)
        # A bounded preference among relevant evidence, not a replacement for
        # semantic relevance or proof that a provision has been superseded.
        recency_boost = 0.0
        if use_recency and document_date and (lexical > 0 or identifier_match > 0):
            age_years = (today - document_date).days / 365.25
            recency_boost = 0.03 / (1.0 + age_years / 5.0)
        base_score = max(0.0, min(1.0, candidate["base_score"]))
        fusion = metadata.get("retrieval_fusion") or {}
        fusion_boost = min(0.03, max(0, int(fusion.get("query_hits") or 1) - 1) * 0.01)
        noise_penalty = 0.12 if looks_like_noise(candidate.get("text") or "") else 0.0
        boost = (
            (0.04 * lexical)
            + (0.08 * identifier_match)
            + (0.03 * field_overlap)
            + (0.02 * year_match)
            + (0.01 * intent_match)
            + recency_boost
            + fusion_boost
        )
        rerank_score = base_score + boost - min(noise_penalty, 0.08)
        candidate["score"] = max(0.0, min(1.0, rerank_score))
        candidate["metadata"] = {
            **metadata,
            "retrieval": {
                "hybrid_score": round(candidate["base_score"], 6),
                "lexical_overlap": round(lexical, 6),
                "identifier_match": round(identifier_match, 6),
                "field_overlap": round(field_overlap, 6),
                "year_match": round(year_match, 6),
                "recency_boost": round(recency_boost, 6),
                "fusion_boost": round(fusion_boost, 6),
                "applicable_date": document_date.isoformat() if document_date else None,
                "boost": round(boost, 6),
                "noise_penalty": noise_penalty,
            },
        }

    return sorted(
        candidates,
        key=lambda item: (
            item["score"],
            item["base_score"],
            -(item["hybrid_rank"] if item["hybrid_rank"] is not None else 10_000),
        ),
        reverse=True,
    )


def diversify_contexts(
    candidates: list[dict],
    limit: int,
    max_per_source: int | None = None,
    duplicate_threshold: float | None = None,
) -> list[dict]:
    selected = []
    source_counts: Counter[str] = Counter()
    max_per_source = int(os.getenv("RETRIEVAL_MAX_PER_SOURCE", "0")) if max_per_source is None else max_per_source
    duplicate_threshold = float(os.getenv("RETRIEVAL_DUPLICATE_THRESHOLD", "0.82")) if duplicate_threshold is None else duplicate_threshold
    deferred = []
    selective = env_bool("RAG_COST_OPTIMIZATIONS", True) and env_bool("RAG_SELECTIVE_EVIDENCE", True)

    for candidate in candidates:
        if selective and any(evidence_contains(item, candidate) for item in selected):
            continue
        if max_per_source > 0 and source_counts[candidate["source"]] >= max_per_source:
            deferred.append(candidate)
            continue
        if not selective and any(text_similarity(candidate["text"], item["text"]) >= duplicate_threshold for item in selected):
            deferred.append(candidate)
            continue
        selected.append(candidate)
        source_counts[candidate["source"]] += 1
        if len(selected) >= limit:
            return selected

    for candidate in deferred:
        if selective and any(evidence_contains(item, candidate) for item in selected):
            continue
        if candidate["id"] not in {item["id"] for item in selected}:
            selected.append(candidate)
        if len(selected) >= limit:
            break
    return selected


def evidence_contains(existing: dict, candidate: dict) -> bool:
    """Only remove verbatim redundancy within a known document and section.

    Similar wording alone cannot establish equivalence of legal provisions.
    Keep provenance/date variants, including identical rules in different documents.
    """
    if not existing.get("document_id") or not existing.get("section_heading"):
        return False
    fields = ("document_id", "source", "section_heading")
    if any(existing.get(field) != candidate.get(field) for field in fields):
        return False
    left_meta, right_meta = temporal_metadata(existing), temporal_metadata(candidate)
    if any(left_meta.get(field) != right_meta.get(field) for field in ("issued_date", "effective_date")):
        return False
    left = " ".join((existing.get("text") or "").split())
    right = " ".join((candidate.get("text") or "").split())
    # Preserve case, punctuation and boundaries; 100 must not match 1000.
    return bool(right and re.search(r"(?<!\w)" + re.escape(right) + r"(?!\w)", left))


def expand_neighbors(
    anchors: list[dict],
    candidates: list[dict],
    repository: DocumentRepository,
    limit: int,
    enabled: bool | None = None,
    question: str = "",
    protected_count: int = 2,
) -> list[dict]:
    enabled = env_bool("RETRIEVAL_EXPAND_NEIGHBORS", True) if enabled is None else enabled
    if not anchors or not enabled or not hasattr(repository, "neighbor_chunks"):
        return anchors[:limit]

    query_terms = meaningful_terms(question)
    consider_related = bool(query_terms) and limit > protected_count
    anchor_limit = min(len(anchors), 8) if consider_related else max(1, min(len(anchors), math.ceil(limit * 0.6)))
    pool = list(anchors)
    selective = env_bool("RAG_COST_OPTIMIZATIONS", True) and env_bool("RAG_SELECTIVE_EVIDENCE", True)
    if selective and len(pool) >= limit and not consider_related:
        return pool[:limit]
    seen_ids = {context["id"] for context in pool}
    batched = None
    if (consider_related or PipelineSettings.read().batch_neighbors) and hasattr(repository, "neighbor_chunks_many"):
        with stage("neighbor_batch"):
            batched = repository.neighbor_chunks_many(anchors[:anchor_limit])
    for anchor in anchors[:anchor_limit]:
        revision_id = (anchor.get("metadata") or {}).get("index_revision_id")
        revision_options = {"revision_id": revision_id} if revision_id else {}
        rows = (
            batched.get(str(anchor["id"]), [])
            if batched is not None
            else repository.neighbor_chunks(anchor["document_id"], anchor["chunk_index"], radius=1, **revision_options)
        )
        for row in rows:
            if row["id"] in seen_ids or row["chunk_index"] == anchor["chunk_index"]:
                continue
            neighbor = context_from_row({**row, "similarity": anchor["base_score"] * 0.82}, rank=None)
            neighbor["score"] = anchor["score"] * 0.82
            neighbor["evidence_role"] = "neighbor"
            neighbor["metadata"] = {
                **neighbor["metadata"],
                "retrieval": {"expanded_from_chunk": anchor["chunk_index"]},
            }
            if selective and any(evidence_contains(item, neighbor) for item in pool):
                continue
            pool.append(neighbor)
            seen_ids.add(neighbor["id"])
            if not selective and not consider_related and len(pool) >= limit:
                break
        if not selective and not consider_related and len(pool) >= limit:
            break

    if consider_related:
        from evidence_policy import QUALIFICATION

        anchored_terms = {
            (anchor["document_id"], anchor["chunk_index"]): meaningful_terms(anchor["text"])
            for anchor in anchors
        }
        related = []
        for item in pool[len(anchors) :]:
            terms = meaningful_terms(item["text"]) & query_terms
            parent = (item["document_id"], item["metadata"]["retrieval"]["expanded_from_chunk"])
            novel = terms - anchored_terms[parent]
            qualifies = bool(QUALIFICATION.search(item["text"]))
            if len(terms) >= 2 and (novel or qualifies):
                related.append((len(novel), int(qualifies), len(terms), item["score"], item))
        if related:
            preferred = max(related, key=lambda result: result[:-1])[-1]
            tail = (item for item in pool[protected_count:] if item is not preferred)
            return [*pool[:protected_count], preferred, *tail][:limit]

    if selective:
        # All direct matches retain priority. Among adjacent passages, protect
        # qualifications before spending the remaining slots on generic context.
        from evidence_policy import QUALIFICATION

        neighbors = pool[len(anchors) :]
        neighbors.sort(
            key=lambda item: (bool(QUALIFICATION.search(item["text"])), item["score"]),
            reverse=True,
        )
        pool = [*anchors, *neighbors]
    return pool[:limit]


def pack_contexts(contexts: list[dict], limit: int, token_budget: int) -> list[dict]:
    """Keep ranked evidence within a predictable prompt budget."""
    selected: list[dict] = []
    used_tokens = 0
    for context in contexts:
        token_estimate = int(context.get("token_estimate") or count_tokens(context.get("text") or ""))
        if selected and used_tokens + token_estimate > token_budget:
            continue
        selected.append(context)
        used_tokens += token_estimate
        if len(selected) >= limit or used_tokens >= token_budget:
            break
    return selected


def retrieval_confidence(contexts: list[dict]) -> float:
    if not contexts:
        return 0.0
    matched = [candidate_strength(context) for context in contexts if context.get("evidence_role") == "matched"] or [
        candidate_strength(contexts[0])
    ]
    top = matched[0]
    supporting = sum(1 for score in matched[1:3] if score >= top * 0.75)
    return round(min(1.0, top + min(0.12, supporting * 0.06)), 4)


def retrieval_is_confident(contexts: list[dict]) -> bool:
    return bool(contexts) and retrieval_confidence(contexts) >= float(os.getenv("RETRIEVAL_CONFIDENCE_THRESHOLD", "0.01"))


def min_context_score() -> float:
    return float(os.getenv("RETRIEVAL_MIN_CONTEXT_SCORE", "0.0"))


def candidate_strength(context: dict) -> float:
    return max(float(context.get("score") or 0), float(context.get("base_score") or 0) * 0.5)


def meaningful_terms(text: str) -> set[str]:
    if PipelineSettings.read().evidence == "v2":
        from evidence_policy import unicode_terms

        return unicode_terms(text, STOP_WORDS)
    return {token for token in re.findall(r"[a-z0-9]+(?:\.[a-z0-9]+)*", text.lower()) if len(token) > 1 and token not in STOP_WORDS}


def identifier_keys(identifiers: list[str]) -> set[str]:
    return {re.sub(r"[^a-z0-9]+", "", identifier.lower()) for identifier in identifiers if identifier}


def query_intent(question: str) -> str | None:
    lowered = question.lower()
    if re.search(r"\b(how|process|procedure|workflow|steps?)\b", lowered):
        return "procedure"
    if re.search(r"\b(faq|question|answer)\b", lowered):
        return "faq"
    if re.search(r"\b(table|schedule|fee|rate|amount)\b", lowered):
        return "table"
    return None


def looks_like_noise(text: str) -> bool:
    dotted_lines = len(re.findall(r"[.…·]{4,}\s*\d+\s*$", text, re.MULTILINE))
    short_lines = [line for line in text.splitlines() if line.strip()]
    return dotted_lines >= 2 or (len(short_lines) >= 8 and dotted_lines >= len(short_lines) * 0.25)


def text_similarity(left: str, right: str) -> float:
    left_terms = meaningful_terms(left)
    right_terms = meaningful_terms(right)
    if not left_terms or not right_terms:
        return 0.0
    return len(left_terms & right_terms) / len(left_terms | right_terms)


def env_bool(name: str, default: bool = False) -> bool:
    raw = os.getenv(name)
    if raw is None:
        return default
    return raw.strip().lower() in {"1", "true", "yes"}


def format_source(record: dict) -> str:
    source = (record.get("metadata") or {}).get("display_source") or record["source"]
    page_start = record.get("page_start")
    page_end = record.get("page_end")
    if page_start is None:
        return source
    if page_start == page_end:
        return f"{source}, page {page_start}"
    return f"{source}, pages {page_start}-{page_end}"


def source_payload(contexts: list[dict]) -> list[dict]:
    return [
        {
            "citation_number": index,
            "document_id": str(ctx["document_id"]),
            "source": ctx["source"],
            "display_source": format_source(ctx),
            "page_start": ctx.get("page_start"),
            "page_end": ctx.get("page_end"),
            "chunk_index": ctx["chunk_index"],
            "section_heading": ctx.get("section_heading"),
            "score": round(ctx["score"], 4),
            "evidence_role": ctx.get("evidence_role", "matched"),
            "text": ctx["text"],
        }
        for index, ctx in enumerate(contexts, start=1)
    ]


def cited_source_payload(answer: str, contexts: list[dict]) -> list[dict]:
    cited_numbers = {
        int(value)
        for citation in re.findall(r"\[((?:\d+\s*,\s*)*\d+)\]", answer)
        for value in re.findall(r"\d+", citation)
        if 1 <= int(value) <= len(contexts)
    }
    return [source for source in source_payload(contexts) if source["citation_number"] in cited_numbers]


def chunk_row(document_id: str, chunk: dict) -> dict:
    return {
        "document_id": document_id,
        "source": chunk["source"],
        "chunk_index": chunk["chunk_index"],
        "chunk_type": chunk["chunk_type"],
        "section_heading": chunk["section_heading"],
        "page_start": chunk["page_start"],
        "page_end": chunk["page_end"],
        "content": chunk["content"],
        "token_estimate": chunk["token_estimate"],
        "metadata": chunk["metadata"],
        "embedding": embed_text(embedding_text(chunk)),
    }


def generate_with_gemini(
    prompt: str,
    *,
    operation: str = "answer_direct",
    system_instruction: str | None = None,
) -> str:
    return gemini_client.generate(
        prompt,
        operation=operation,
        system_instruction=system_instruction,
    )


def generate_structured_with_gemini(
    prompt: str,
    schema: dict,
    *,
    operation: str,
    system_instruction: str | None = None,
) -> dict:
    return gemini_client.generate_structured(
        prompt,
        schema,
        operation=operation,
        system_instruction=system_instruction,
    )
