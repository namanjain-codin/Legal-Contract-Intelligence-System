# Legal Risk Detection System

An AI-powered system that ingests documents (PDF, DOCX, PPTX, Excel, Images, ZIP archives, and web pages), builds a hybrid search index, and provides :

1. **Legal Risk Detection** — Automatically scans sponsorship/commercial agreements for risky, ambiguous, or one-sided clauses across 15 risk categories.

## Architecture

```
Document → Extract Text → Chunk → Embed (NVIDIA NV-EmbedQA) → Store (Astra DB)
                                      ↓
                              Build Inverted Index (Keywords)
                                      ↓
Query → Hybrid Retrieval (Semantic + Keyword) → Cross-Encoder Reranking → LLM Answer (Llama 3.3)
```

### Key Components

| Component | Technology |
|-----------|-----------|
| LLM (Q&A + Risk Analysis) | Meta Llama 3.3 70B via NVIDIA NIM |
| Vision OCR | Meta Llama 3.2 90B Vision via NVIDIA NIM |
| Embeddings | NVIDIA NV-EmbedQA 1B v2 (2048-dim) |
| Reranker | BAAI BGE Reranker Base (CrossEncoder) |
| Vector Store | DataStax Astra DB (Cassandra) |
| Caching | Redis (document deduplication) |
| API Framework | FastAPI |
| Translation | Google Translator (auto language detection) |

## Prerequisites

- **Python 3.10+**
- **Redis** — running locally or a hosted instance
- **DataStax Astra DB** — free tier works ([astra.datastax.com](https://astra.datastax.com))
- **NVIDIA API Key** — free credits available ([build.nvidia.com](https://build.nvidia.com))

## Setup & Installation

### 1. Clone the repository

```bash
git clone https://github.com/Deepee-2909/BTP.git
cd BTP
```

### 2. Create a virtual environment

```bash
python -m venv venv
source venv/bin/activate  # On Windows: venv\Scripts\activate
```

### 3. Install dependencies

```bash
pip install -r requirements.txt
```

### 4. Configure environment variables

```bash
cp .env.example .env
```

Edit `.env` and fill in your credentials:

| Variable | Description |
|----------|-------------|
| `REDIS_URL` | Redis connection URL (default: `redis://localhost:6379`) |
| `ASTRA_DB_API_ENDPOINT` | Your Astra DB API endpoint |
| `ASTRA_DB_APPLICATION_TOKEN` | Your Astra DB application token |
| `NVIDIA_API_KEY` | Your NVIDIA NIM API key (starts with `nvapi-`) |

### 5. Start Redis (if running locally)

```bash
redis-server
```

### 6. Run the API server

```bash
uvicorn api_wrapper:app --host 0.0.0.0 --port 8000
```

Open `http://localhost:8000` in a browser for the web UI. Interactive API docs are at `http://localhost:8000/docs`.

## Web UI

The FastAPI server also serves a small frontend (`static/`, plain HTML/CSS/JS, no build step):

1. **Upload** a contract (drag and drop or browse). Supported: PDF, DOCX, PPTX, XLSX/XLS, PNG/JPG, ZIP, up to 25 MB.
2. **Progress**: a progress bar driven by real pipeline milestones (text extracted, chunks indexed, embedding batches done, vectors stored, clauses retrieved per category, and each of the 15 category analyses finishing). Re-uploading a file that's already indexed skips straight to analysis. Reloading the page resumes the running job.
3. **Report**: risk counts, then one card per flagged clause showing the quoted clause, its risk level and categories, why it is risky, and a suggested negotiation. Filter by risk level or category, search the text, and download the report as JSON.
4. **Chat**: "Ask about this contract" opens an assistant beside the report (full screen on mobile). Each clause card also has an "Ask about this" button.

## Contract Chatbot

The chatbot (`chat.py`) answers questions about the analysed contract from two sources, both given to the LLM on every question:

| Tag | Source | How it is provided |
|-----|--------|--------------------|
| `[C1]…[Cn]` | The risk report on screen (numbers match the clause cards) | Sent by the browser, included in full |
| `[D1]…[Dk]` | Passages of the contract itself | Retrieved per question from the document index |

How one question is answered:

1. **Clause references:** code finds clause numbers the user typed ("clause 10", "#10"). "Section 10" / "Article 10" are treated as the contract's own numbering.
2. **Query rewrite** (LLM, only when there is chat history or a clause reference): turns the question into a standalone search query in contract wording, and resolves indirect references ("it", "the payment trap") to report clause numbers, using a one-line-per-clause index of the report.
3. **Retrieval:**
   - *Search A*: for each referenced clause, its own text finds the chunk that contains it, plus the neighbouring chunks. These are always kept.
   - *Search B*: the existing hybrid search + reranker with the rewritten query, top 8.
4. **Answer** (LLM, streamed): the system prompt explains what `[C]` and `[D]` are and when to use each. It requires a citation for every fact about the contract, says the contract text wins over the report if they disagree, and says to report what couldn't be found instead of guessing. General legal explanations are allowed but marked "In general".
5. **Citation check:** citations pointing to sources that weren't provided are removed. In the UI, `[C#]` chips scroll to the clause card and `[D#]` chips show the passage.

The browser keeps the conversation and sends the last 3 exchanges with each question (with `[D#]` tags removed, since those numbers restart every turn), so the server stores no chat state. Settings are at the top of `chat.py`.

## API Endpoints

### `POST /api/analyze/upload` — Upload a contract (used by the web UI)

Multipart upload with a `file` field. Returns `202` immediately with `{"job_id", "document_id"}`; the analysis runs in the background.

```bash
curl -F "file=@contract.pdf" http://localhost:8000/api/analyze/upload
```

The document ID is the file name plus a hash of the file contents, so re-uploading the same file reuses its index.

### `GET /api/jobs/{job_id}` — Job progress and result

Returns `status` (`queued` / `running` / `done` / `error`), `stage`, `progress` (0–100), `message`, `cached`, `elapsed_seconds`, and, once done, `result` (the same structure as the `/analyze` JSON output). Jobs are held in memory (single server process) and kept for one hour after finishing.

### `POST /api/chat` — Ask a question about an analysed contract

```json
{
  "document_id": "sponsorshipagreement-a1b2c3d4",
  "question": "Why is clause 2 risky, and does the University indemnify me anywhere?",
  "report": [ ...risky_clauses from the analysis result, in card order... ],
  "history": [ {"role": "user", "content": "..."}, {"role": "assistant", "content": "..."} ]
}
```

Streams newline-delimited JSON events: `status` (progress message), `sources` (`search_query`, `referenced_clauses`, and the `excerpts` labelled D1…Dk), `token` (answer text as it is generated), then `done` (the final answer with invalid citations removed) or `error`. Returns `404` if the document hasn't been indexed.

### `POST /analyze` — Legal Risk Detection from a URL

Analyze a contract/agreement for risky clauses (synchronous; waits for the full result):

```json
{
  "document": "https://example.com/sponsorship-agreement.pdf",
  "format": "text"
}
```

Returns a detailed risk report covering 15 categories (keys defined in `RISK_CATEGORY_KEYS` in `worker.py`):

| Key | Covers |
|-----|--------|
| `termination` | Termination and cancellation clauses, exit penalties and conditions |
| `exclusivity` | Exclusivity, non-compete, limits on working with competitors |
| `liability` | Indemnification, liability limits, insurance |
| `ip` | Intellectual property, brand usage, content approval |
| `payment` | Payment terms, fees, royalties, revenue sharing, financial penalties |
| `performance` | Obligations, deliverables, milestones, non-performance consequences |
| `dispute` | Dispute resolution, governing law, jurisdiction, arbitration |
| `confidentiality` | Confidentiality, non-disclosure, data protection |
| `renewal` | Renewal, auto-renewal, amendments |
| `morality` | Morality clauses, reputation protection, immediate termination grounds |
| `compliance` | Anti-bribery, anti-corruption, sanctions, procurement, regulatory compliance |
| `warranties` | Representations, warranties, disclaimers, breach of warranty |
| `assignment` | Assignment, sub-licensing, change of control, transfer of rights |
| `force_majeure` | Force majeure, event cancellation, postponement, refunds, make-goods |
| `post_termination` | Survival clauses, branding removal, sell-off periods, post-term use of marks |

Set `"format": "json"` for structured JSON output.

#### Incomplete analyses (`categories_failed`)

Each category is one LLM call, and the 15 calls run in parallel. On a free NVIDIA tier, bursts of requests can be rate-limited (HTTP 429). Model calls that fail with a rate limit, timeout or 5xx error are retried with exponential back-off (about 2, 4, 8 and 16 s, honouring `Retry-After`; settings `LLM_MAX_ATTEMPTS`, `LLM_RETRY_BASE_DELAY` in `worker.py`), and the progress message says when it is waiting. A category that still fails, or whose model output can't be parsed, is **not** treated as "no risks": it is listed in `categories_failed` (`{"category", "reason"}`) in the JSON response, as a warning in the text report, and as a banner with an "Analyse again" button in the web UI. The chatbot's model calls use the same retries.

### `GET /health` — Health Check

Returns `{"message": "DeepRead AI - Legal Risk Detection API is live"}`. (`GET /` now serves the web UI.)

## RAG Pipeline Tuning

Optional parameters to fine-tune retrieval:

| Parameter | Default | Description |
|-----------|---------|-------------|
| `semantic_weight` | 0.7 | Weight for semantic (vector) search results |
| `keyword_weight` | 0.3 | Weight for keyword (inverted index) search results |
| `k_semantic` | 30 | Number of semantic search candidates |
| `k_keyword` | 30 | Number of keyword search candidates |
| `k_rerank` | 15 | Final number of contexts after reranking |

## Project Structure

```
├── worker.py           # Core RAG pipeline, indexing, retrieval, and LLM logic
├── api_wrapper.py      # FastAPI REST API layer, upload jobs, chat endpoint, serves the web UI
├── chat.py             # Contract chatbot: query rewrite, clause-aware retrieval, cited answers
├── static/             # Web UI (index.html, styles.css, app.js)
├── evals/
│   ├── evaluate.py     # Evaluation harness (3 metrics, see below)
│   ├── benchmark.json  # Benchmark: one query + ground-truth clauses per risk category
│   ├── documents/      # Contracts referenced by the benchmark
│   └── results/        # Generated reports (eval_report.csv, eval_details.json)
├── requirements.txt    # Python dependencies
├── .env.example        # Environment variable template
└── .gitignore
```

## Evaluation

The pipeline is evaluated with a hybrid approach: one reference-based metric computed in code, and two LLM-as-a-judge metrics. Each metric is scored per risk category and macro-averaged.

| Metric | What it measures | Method |
|--------|------------------|--------|
| **Context Recall@k** | Did retrieval find the right clauses? Fraction of the benchmark's ground-truth clauses present in the top-k retrieved chunks (k = `k_rerank`). | Reference-based: 5-word shingle overlap, a clause counts as retrieved at ≥ 60% coverage |
| **Faithfulness** | Are the flagged risks grounded in the contract? The quoted clause and every factual statement in the explanation are checked against the full retrieved context. Opinions and recommendations are not graded. | LLM-as-a-judge, yes/no per claim; score = supported / total |
| **Category Precision** | Is each flagged clause reported under the right risk category? | LLM-as-a-judge, yes/no per clause; score = in-category / flagged |

Run from the repository root (needs the same `.env` as the API):

```bash
python -m evals.evaluate
```

The benchmark contract is indexed automatically if Redis doesn't already mark it as processed. Useful options:

- `--reuse-outputs`: re-grade the last saved pipeline run (`evals/results/pipeline_outputs.json`) without calling retrieval or the analysis LLM again.
- `--judge-model <id>`: choose the NVIDIA NIM judge model (default `nvidia/nemotron-3-ultra-550b-a55b`, or set `EVAL_JUDGE_MODEL`). Use a judge at least as strong as the model being graded.

## Supported Document Formats

| Format | Extensions |
|--------|-----------|
| PDF | `.pdf` |
| Word | `.docx` |
| PowerPoint | `.pptx` |
| Excel | `.xlsx`, `.xls` |
| Images (OCR) | `.jpg`, `.jpeg`, `.png` |
| ZIP Archives | `.zip` (processes all supported files inside) |
| Web Pages | Any URL without a file extension |
