# --- DeepRead AI: contract Q&A chatbot ---
#
# Answers questions about one analysed contract using two sources:
#   [C1]…[Cn]  the risk report the user is looking at (sent by the browser, included in full)
#   [D1]…[Dk]  passages of the contract itself, found by searching the document index
#
# Flow for one question (see answer_chat_question):
#   1. find clause numbers the user typed ("clause 10", "#10")              -> code
#   2. rewrite the question into a search query (only if there is chat
#      history or a clause reference) and resolve indirect references       -> LLM
#   3. Search A: each referenced clause's own text -> its chunk + neighbours
#      Search B: hybrid search + reranker with the search query -> top k    -> Astra + reranker
#   4. build the prompt (rules + history + report + excerpts + question)    -> code
#   5. stream the answer, then strip citations that point to nothing        -> LLM + code

import asyncio
import json
import re
from typing import Any, AsyncIterator, Dict, List, Optional, Tuple

from worker import (
    GENERATION_MODEL,
    call_with_retry,
    RAG_CONFIG,
    get_embeddings_sync,
    hybrid_retrieve_async,
    rerank_contexts_batch,
)

# --- Configuration ---
CHAT_MODEL = GENERATION_MODEL          # answer model
REWRITE_MODEL = GENERATION_MODEL       # query-rewrite model (one short JSON line)
CHAT_HISTORY_TURNS = 3                 # past exchanges (user + assistant) sent to the LLM
SEARCH_B_TOP_K = 8                     # reranked passages kept from the question search
NEIGHBOUR_WINDOW = 1                   # chunks fetched on each side of a referenced clause
MAX_CLAUSES_WITH_NEIGHBOURS = 3        # beyond this, a referenced clause gets only its own chunk
MAX_REFERENCED_CLAUSES = 6
ANSWER_TEMPERATURE = 0.1
ANSWER_MAX_TOKENS = 1500
REWRITE_MAX_TOKENS = 200
REWRITE_TIMEOUT_S = 30

# A short phrase in brackets made only of source tags, e.g. [C10], [D3], [C6, D3], [D1; D4]
_CITATION_GROUP = re.compile(r"\[\s*([CD]\d{1,3}(?:\s*[,;]\s*[CD]\d{1,3})*)\s*\]")
_TAG = re.compile(r"([CD])(\d{1,3})")


# --- 1. Clause references typed by the user ---

def find_clause_references(question: str) -> List[int]:
    """Clause numbers the user typed: "clause 10", "clause #10", "clause no. 10",
    "clauses 2 and 5", "#10". "Section 10" / "Article 10" are the contract's own
    numbering and are deliberately not matched."""
    numbers: List[int] = []
    for match in re.finditer(
        r"\bclauses?\s*(?:no\.?|number|#)?\s*(\d{1,3}(?:\s*(?:,|and|&|or|vs\.?|versus)\s*#?\s*\d{1,3})*)",
        question, flags=re.IGNORECASE,
    ):
        numbers.extend(int(n) for n in re.findall(r"\d{1,3}", match.group(1)))
    numbers.extend(int(n) for n in re.findall(r"(?<![\w&])#\s*(\d{1,3})\b", question))
    return list(dict.fromkeys(numbers))  # de-duplicate, keep order


# --- Formatting helpers ---

def _short(text: str, words: int) -> str:
    parts = (text or "").split()
    return " ".join(parts[:words]) + ("…" if len(parts) > words else "")


def build_clause_index(report: List[Dict[str, Any]]) -> str:
    """One line per report clause, used by the rewrite step to resolve references."""
    return "\n".join(
        f'#{i}: {c.get("risk_level", "").upper()} · {", ".join(c.get("risk_categories", []))}: '
        f'"{_short(c.get("clause_text", ""), 15)}"'
        for i, c in enumerate(report, 1)
    )


def format_report(report: List[Dict[str, Any]]) -> str:
    """The full report as [C1]…[Cn] blocks for the answer prompt."""
    blocks = []
    for i, c in enumerate(report, 1):
        blocks.append(
            f'[C{i}] {c.get("risk_level", "").upper()} risk · {", ".join(c.get("risk_categories", []))}\n'
            f'Clause: "{c.get("clause_text", "")}"\n'
            f'Why risky: {c.get("explanation", "")}\n'
            f'Suggested negotiation: {c.get("recommendation", "")}'
        )
    return "\n\n".join(blocks) if blocks else "(The report flagged no clauses.)"


def _tidy_spaces(text: str) -> str:
    """Tidies spacing left behind after removing citation tags."""
    text = re.sub(r"[ \t]{2,}", " ", text)
    return re.sub(r"[ \t]+([.,;:!?])", r"\1", text)


def strip_document_citations(text: str) -> str:
    """Removes [D#] tags from a past answer: D numbers restart every turn, so old ones
    would point at the wrong passages. [C#] tags are stable and are kept."""
    def keep_c(match: re.Match) -> str:
        tags = [t for t in re.split(r"\s*[,;]\s*", match.group(1)) if t.startswith("C")]
        return f"[{', '.join(tags)}]" if tags else ""
    return _tidy_spaces(_CITATION_GROUP.sub(keep_c, text))


def clean_citations(text: str, num_clauses: int, num_excerpts: int) -> str:
    """Drops citation tags that point to sources that were not provided, e.g. [C15]
    when the report has 13 clauses. Valid tags are normalised to [C1][D3] form."""
    limits = {"C": num_clauses, "D": num_excerpts}
    def fix(match: re.Match) -> str:
        valid = [f"[{k}{n}]" for k, n in _TAG.findall(match.group(1)) if 1 <= int(n) <= limits[k]]
        return "".join(valid)
    return _tidy_spaces(_CITATION_GROUP.sub(fix, text))


def _prepare_history(history: List[Dict[str, str]], max_chars: int) -> List[Dict[str, str]]:
    """Last CHAT_HISTORY_TURNS exchanges, [D#] tags stripped, long answers trimmed."""
    recent = [m for m in history if m.get("role") in ("user", "assistant") and m.get("content")]
    recent = recent[-2 * CHAT_HISTORY_TURNS:]
    prepared = []
    for m in recent:
        content = m["content"]
        if m["role"] == "assistant":
            content = strip_document_citations(content)
        if len(content) > max_chars:
            content = content[:max_chars].rsplit(" ", 1)[0] + " …"
        prepared.append({"role": m["role"], "content": content})
    return prepared


# --- 2. Query rewrite ---

REWRITE_SYSTEM_PROMPT = """You prepare search queries for a contract search engine. Given a conversation about a contract and the user's latest question, return JSON:

{"search_query": "...", "referenced_clauses": [...]}

search_query:
- A standalone query that finds the contract passages needed to answer the latest question.
- Make it descriptive: about 6-15 words naming the subject and, where relevant, which party does what to whom (e.g. "University obligation to indemnify Contractor", not just "indemnify"). If the question has several parts, cover each part.
- Replace pronouns and references ("it", "that clause", "the second one") with what they refer to in the conversation.
- Replace report clause numbers ("clause 10", "#10") with the subject of that clause, taken from the clause index.
- Use contract wording (e.g. "indemnify", "terminate", "limitation of liability"), not chat wording ("why", "explain", "is it bad").
- If the question is already standalone, return it unchanged.

referenced_clauses:
- The report clause numbers the latest question is about, whether named directly ("clause 10") or indirectly ("it" meaning clause 2, "the payment trap" meaning the high-risk payment clause). [] if none.

Return only the JSON object, nothing else."""


async def rewrite_query(
    question: str, history: List[Dict[str, str]], report: List[Dict[str, Any]], services: Dict[str, Any]
) -> Tuple[Optional[str], List[int]]:
    """Returns (search_query, referenced_clauses), or (None, []) if the rewrite failed."""
    conversation = "\n".join(
        f'{"User" if m["role"] == "user" else "Assistant"}: {m["content"]}'
        for m in _prepare_history(history, max_chars=400)
    ) or "(none)"
    user_prompt = (
        f"CLAUSE INDEX\n{build_clause_index(report) or '(no clauses)'}\n\n"
        f"CONVERSATION\n{conversation}\n\n"
        f"LATEST QUESTION\n{question}"
    )
    try:
        response = await asyncio.wait_for(
            call_with_retry(
                lambda: services["async_openai_client"].chat.completions.create(
                    model=REWRITE_MODEL,
                    messages=[{"role": "system", "content": REWRITE_SYSTEM_PROMPT},
                              {"role": "user", "content": user_prompt}],
                    temperature=0.0,
                    max_tokens=REWRITE_MAX_TOKENS,
                ),
                label="Chat query rewrite",
            ),
            timeout=REWRITE_TIMEOUT_S,  # overall budget; on timeout the original question is used
        )
        raw = response.choices[0].message.content or ""
        match = re.search(r"\{[\s\S]*\}", raw)
        data = json.loads(match.group(0) if match else raw)
        query = str(data.get("search_query", "")).strip()
        clauses = [int(n) for n in data.get("referenced_clauses", []) if str(n).strip().isdigit()]
        print(f"🔁 Rewrite: {question!r} -> {query!r}, clauses={clauses}")
        return (query or None), clauses
    except Exception as e:
        print(f"⚠️ Query rewrite failed, falling back to the original question: {e}")
        return None, []


# --- 3. Retrieval ---

def _chunk_index(chunk_id: str) -> Optional[int]:
    match = re.search(r"-chunk-(\d+)$", chunk_id)
    return int(match.group(1)) if match else None


def _shingle_overlap(clause: str, chunk: str, n: int = 5) -> float:
    """Fraction of the clause's n-word sequences that appear in the chunk."""
    clause_words = re.findall(r"\w+", clause.lower())
    chunk_text = " ".join(re.findall(r"\w+", chunk.lower()))
    if len(clause_words) < n:
        return 1.0 if " ".join(clause_words) in chunk_text else 0.0
    shingles = {" ".join(clause_words[i:i + n]) for i in range(len(clause_words) - n + 1)}
    return sum(1 for s in shingles if s in chunk_text) / len(shingles)


def _blocking_find_clause_chunks(
    clause_text: str, document_id: str, services: Dict[str, Any], with_neighbours: bool
) -> List[Tuple[int, str]]:
    """Search A for one clause: finds the chunk that contains the clause (vector search on
    the clause's own text, then picks the candidate with the most verbatim overlap) and
    adds the chunks immediately before and after it. Returns [(chunk_index, text)]."""
    collection = services["vector_collection"]
    embedding = get_embeddings_sync([clause_text[:2000]], services["sync_openai_client"])[0]
    candidates = list(collection.find(
        sort={"$vector": embedding}, limit=5,
        projection={"_id": 1, "text": 1}, filter={"document_id": document_id},
    ))
    if not candidates:
        return []
    best = max(candidates, key=lambda d: _shingle_overlap(clause_text, d.get("text", "")))
    best_index = _chunk_index(best["_id"])
    if best_index is None or not with_neighbours:
        return [(best_index if best_index is not None else -1, best["text"])]

    wanted = [best_index + offset for offset in range(-NEIGHBOUR_WINDOW, NEIGHBOUR_WINDOW + 1) if best_index + offset >= 0]
    docs = collection.find(
        filter={"_id": {"$in": [f"{document_id}-chunk-{i}" for i in wanted]}},
        projection={"_id": 1, "text": 1},
    )
    found = {_chunk_index(d["_id"]): d["text"] for d in docs}
    return [(i, found[i]) for i in wanted if i in found]


async def _search_question(search_query: str, document_id: str, services: Dict[str, Any]) -> List[str]:
    """Search B: the existing hybrid retrieval + weighted reranker, top SEARCH_B_TOP_K."""
    candidates = await hybrid_retrieve_async(
        search_query, document_id, services, RAG_CONFIG["k_semantic"], RAG_CONFIG["k_keyword"]
    )
    if not candidates:
        return []
    total = RAG_CONFIG["semantic_weight"] + RAG_CONFIG["keyword_weight"]
    reranked = await asyncio.to_thread(
        rerank_contexts_batch, [search_query], [candidates], services,
        RAG_CONFIG["semantic_weight"] / total, RAG_CONFIG["keyword_weight"] / total, SEARCH_B_TOP_K,
    )
    return reranked[0]


async def retrieve_excerpts(
    search_query: str, clauses: List[int], report: List[Dict[str, Any]],
    document_id: str, services: Dict[str, Any],
) -> List[Dict[str, Any]]:
    """Runs Search A (per referenced clause) and Search B in parallel, then merges:
    clause passages first (always kept), then reranked question passages, no duplicates."""
    clause_tasks = [
        asyncio.to_thread(
            _blocking_find_clause_chunks, report[n - 1].get("clause_text", ""), document_id, services,
            i < MAX_CLAUSES_WITH_NEIGHBOURS,
        )
        for i, n in enumerate(clauses)
    ]
    *clause_results, question_results = await asyncio.gather(
        *clause_tasks, _search_question(search_query, document_id, services)
    )

    excerpts: List[Dict[str, Any]] = []
    seen_texts = set()
    for n, chunks in zip(clauses, clause_results):
        for chunk_index, text in chunks:
            if text in seen_texts:
                continue
            seen_texts.add(text)
            excerpts.append({"text": text, "chunk": chunk_index, "origin": f"clause {n}"})
    for text in question_results:
        if text in seen_texts:
            continue
        seen_texts.add(text)
        excerpts.append({"text": text, "chunk": None, "origin": "search"})

    for i, excerpt in enumerate(excerpts, 1):
        excerpt["tag"] = f"D{i}"
    return excerpts


# --- 4. Answer prompt ---

ANSWER_SYSTEM_PROMPT = """You are DeepRead's contract assistant. You help a user understand one contract and the risk report that was generated for it.

You will receive two kinds of sources with every question:

1. RISK REPORT: clauses [C1], [C2], … that an AI analysis flagged as risky. Each has the clause text, risk level, categories, why it is risky, and a suggested negotiation. The numbers match the clause cards the user sees, so "clause 10" or "#10" means [C10].
   → Use it when the user asks about a flagged clause, why something is risky, what to negotiate, or which risks are most serious.
   → The report is an AI's opinion, not part of the contract.

2. CONTRACT EXCERPTS: passages [D1], [D2], … from the contract itself, retrieved for this question.
   → Use them for what the contract actually says: terms, dates, amounts, obligations, definitions, and anything the report does not cover.
   → They are only the passages the search found, not the whole contract.

Rules:
- Base every statement about this contract on the sources and cite each one inline right after the fact, e.g. [C2] or [D4]. Cite several sources as [C2][D4]. Use both kinds when the question needs both.
- If the risk report and the contract excerpts disagree about what the contract says, trust the contract excerpts and point out the difference.
- If the sources don't contain the answer, say what you could not find. Say "I couldn't find this in the sections I searched", never "the contract does not contain it": you only see part of the contract.
- You may explain general legal terms or common practice (e.g. what "indemnify" means). Start that part with "In general," and do not cite it, since it is not from this contract.
- Do not give definitive legal advice. Be clear and concise and use plain language. Use short paragraphs, bullet points ("- ") or **bold** labels when they help. Answer in the language of the question."""


def build_answer_messages(
    question: str, history: List[Dict[str, str]], report: List[Dict[str, Any]],
    excerpts: List[Dict[str, Any]], referenced: List[int], invalid: List[int],
) -> List[Dict[str, str]]:
    excerpt_text = "\n\n".join(f'[{e["tag"]}] "{e["text"]}"' for e in excerpts) or "(No passages were found.)"
    notes = []
    if referenced:
        notes.append("The user is referring to report clause(s) " + ", ".join(f"[C{n}]" for n in referenced) + ".")
    if invalid:
        notes.append(
            f"The user mentions clause number(s) {', '.join('#' + str(n) for n in invalid)}, but the report only has "
            f"{len(report)} clauses ([C1]–[C{len(report)}]). Say so instead of guessing." if report else
            "The user mentions a clause number, but the report has no flagged clauses."
        )
    final_user = (
        f"RISK REPORT (AI analysis, {len(report)} flagged clauses)\n\n{format_report(report)}\n\n"
        f"CONTRACT EXCERPTS ({len(excerpts)} passages found by searching the contract)\n\n{excerpt_text}\n\n"
        + (f"NOTE: {' '.join(notes)}\n\n" if notes else "")
        + f"QUESTION: {question}"
    )
    return (
        [{"role": "system", "content": ANSWER_SYSTEM_PROMPT}]
        + _prepare_history(history, max_chars=1500)
        + [{"role": "user", "content": final_user}]
    )


# --- 5. Orchestration ---

async def answer_chat_question(
    question: str, history: List[Dict[str, str]], report: List[Dict[str, Any]],
    document_id: str, services: Dict[str, Any],
) -> AsyncIterator[Dict[str, Any]]:
    """Yields events for the streaming /api/chat response:
    status → sources → token… → done   (or error)."""
    num_clauses = len(report)

    # Step 1: clause numbers typed by the user
    typed = find_clause_references(question)
    typed_valid = [n for n in typed if 1 <= n <= num_clauses]
    invalid = [n for n in typed if not 1 <= n <= num_clauses]

    # Step 2: rewrite only when the question depends on the chat or on report numbering
    search_query, rewrite_clauses = question, []
    if history or typed:
        yield {"type": "status", "message": "Understanding your question…"}
        rewritten, rewrite_clauses = await rewrite_query(question, history, report, services)
        search_query = rewritten or question
    referenced = list(dict.fromkeys(
        typed_valid + [n for n in rewrite_clauses if 1 <= n <= num_clauses]
    ))[:MAX_REFERENCED_CLAUSES]

    # Step 3: Search A + Search B
    yield {"type": "status", "message": "Searching the contract…"}
    excerpts = await retrieve_excerpts(search_query, referenced, report, document_id, services)
    yield {
        "type": "sources",
        "search_query": search_query,
        "referenced_clauses": referenced,
        "excerpts": excerpts,
    }

    # Step 4 + 5: prompt, streamed answer, citation clean-up
    yield {"type": "status", "message": "Writing the answer…"}
    messages = build_answer_messages(question, history, report, excerpts, referenced, invalid)
    answer_parts: List[str] = []
    stream = await call_with_retry(
        lambda: services["async_openai_client"].chat.completions.create(
            model=CHAT_MODEL, messages=messages, temperature=ANSWER_TEMPERATURE,
            max_tokens=ANSWER_MAX_TOKENS, stream=True,
        ),
        label="Chat answer",
    )
    async for chunk in stream:
        if not chunk.choices:
            continue
        delta = chunk.choices[0].delta.content
        if delta:
            answer_parts.append(delta)
            yield {"type": "token", "text": delta}

    answer = clean_citations("".join(answer_parts).strip(), num_clauses, len(excerpts))
    if not answer:
        answer = "Sorry, I couldn't generate an answer. Please try rephrasing your question."
    yield {"type": "done", "answer": answer}
