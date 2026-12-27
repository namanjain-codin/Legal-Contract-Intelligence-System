# --- SECTION 1: IMPORTS & INITIAL SETUP ---

import os
import asyncio
import contextvars
import hashlib
import json
import random
import re
import time
import tempfile
import threading
import zipfile
from collections import defaultdict
from dataclasses import dataclass, field
from typing import Awaitable, List, Tuple, Dict, Any, Callable, Optional
from urllib.parse import urlparse, parse_qsl, urlencode
from pptx import Presentation
import base64
import pandas as pd

# Third-party libraries
import aiohttp
import fitz  # PyMuPDF
import nltk
import openai
import redis
from bs4 import BeautifulSoup
from docx import Document
from dotenv import load_dotenv
from langchain_text_splitters import RecursiveCharacterTextSplitter
from sentence_transformers import CrossEncoder, SentenceTransformer
from astrapy import DataAPIClient
from langdetect import detect
from deep_translator import GoogleTranslator

# Perform initial setup tasks
print("🚀 Worker starting up...")
load_dotenv()
nltk.download('punkt', quiet=True)
nltk.download('stopwords', quiet=True)
os.environ["TOKENIZERS_PARALLELISM"] = "false"


# --- SECTION 2: CONFIGURATION & INITIALIZATION ---

# --- NVIDIA Build: OpenAI-compatible endpoint (replaces paid OpenAI) ---
NVIDIA_BASE_URL = "https://integrate.api.nvidia.com/v1"

# --- Model IDs (served free via NVIDIA NIM) ---
GENERATION_MODEL = "poolside/laguna-xs-2.1"          # Fast, accurate Q&A + legal-risk JSON
VISION_MODEL     = "nvidia/nemotron-3.5-super-vl-120b-a12b"  # image OCR (llama-3.2-90b-vision was retired)
EMBEDDING_MODEL_LOCAL = "BAAI/bge-base-en-v1.5"        # retrieval embeddings, runs on this machine
EMBEDDING_DIMENSION = 768

# Vectors from different embedding models are not comparable, so each embedding
# model gets its own collection and Redis key; changing the model re-indexes everything.
VECTOR_COLLECTION_NAME = "bge_base_vectors_768"
KEYWORD_INDEX_COLLECTION_NAME = "nv_keyword_index"        # model-independent, safe to reuse
PROCESSED_DOCS_KEY = "v4_bge"

def load_environment_config() -> Dict[str, str]:
    """Loads required environment variables and returns them as a dictionary."""
    config = {
        "redis_url": os.getenv("REDIS_URL"),
        "nvidia_api_key": os.getenv("NVIDIA_API_KEY"),
        "astra_db_api_endpoint": os.getenv("ASTRA_DB_API_ENDPOINT"),
        "astra_db_application_token": os.getenv("ASTRA_DB_APPLICATION_TOKEN"),
    }
    if not all(config.values()):
        raise ValueError("One or more essential environment variables are missing.")
    return config

def initialize_services(config: Dict[str, str]) -> Dict[str, Any]:
    """Initializes and returns clients for external services and ML models."""
    print("⚙️ Initializing external services and models...")

    # Initialize clients
    redis_conn = redis.from_url(config["redis_url"])
    # NVIDIA Build exposes an OpenAI-compatible API, so we reuse the OpenAI SDK and
    # simply repoint base_url + key. One nvapi- key powers both LLM and embeddings.
    sync_openai_client = openai.OpenAI(
        api_key=config["nvidia_api_key"], base_url=NVIDIA_BASE_URL
    )
    async_openai_client = openai.AsyncOpenAI(
        api_key=config["nvidia_api_key"], base_url=NVIDIA_BASE_URL
    )
    
    print("🧠 Loading CrossEncoder model for reranking...")
    reranker_model = CrossEncoder('BAAI/bge-reranker-base')
    print("✅ CrossEncoder model loaded.")
    
    print("☁️ Connecting to Astra DB...")
    astra_client = DataAPIClient(config["astra_db_application_token"])
    db = astra_client.get_database(config["astra_db_api_endpoint"])
    print(f"✅ Connected to Astra DB. Keyspace: {db.keyspace}")

    # Setup Astra DB collections
    collection_names = db.list_collection_names()
    
    # Vector collection
    if VECTOR_COLLECTION_NAME in collection_names:
        print(f"Collection '{VECTOR_COLLECTION_NAME}' already exists. Loading it.")
        vector_collection = db.get_collection(VECTOR_COLLECTION_NAME)
    else:
        print(f"Collection '{VECTOR_COLLECTION_NAME}' not found. Creating it...")
        vector_collection = db.create_collection(
            VECTOR_COLLECTION_NAME,
            definition={
                    "vector": {
                    "dimension": EMBEDDING_DIMENSION,
                    "metric": "cosine"
                }
            }
        )
        print("✅ Vector collection created.")

    # Keyword index collection
    if KEYWORD_INDEX_COLLECTION_NAME in collection_names:
        print(f"Collection '{KEYWORD_INDEX_COLLECTION_NAME}' already exists. Loading it.")
        keyword_index_collection = db.get_collection(KEYWORD_INDEX_COLLECTION_NAME)
    else:
        print(f"Collection '{KEYWORD_INDEX_COLLECTION_NAME}' not found. Creating it...")
        keyword_index_collection = db.create_collection(KEYWORD_INDEX_COLLECTION_NAME)
        print("✅ Keyword index collection created.")

    print("✅ Astra DB Collections ready.")
    print("-" * 50)
    
    return {
        "redis_conn": redis_conn,
        "sync_openai_client": sync_openai_client,
        "async_openai_client": async_openai_client,
        "reranker_model": reranker_model,
        "db": db,
        "vector_collection": vector_collection,
        "keyword_index_collection": keyword_index_collection
    }

# --- RAG Pipeline Configuration ---
# Central place for all tunable parameters of the RAG pipeline.
RAG_CONFIG = {
    "semantic_weight": 0.7,
    "keyword_weight": 0.3,
    "k_semantic": 30,
    "k_keyword": 30,
    "k_rerank": 15
}
print(f"✅ RAG pipeline configured with default tuning parameters: {RAG_CONFIG}")


# --- SECTION 3: UTILITY FUNCTIONS ---

# --- Progress reporting ---
# The API sets a callback for the job it is running; the pipeline calls report_progress()
# at each real milestone (chunks embedded, categories analysed, ...). A ContextVar keeps
# concurrent jobs separate and is inherited by asyncio tasks. With no callback set
# (CLI, evals) report_progress() does nothing.
ProgressCallback = Callable[[str, float, str], None]
_progress_callback: contextvars.ContextVar[Optional[ProgressCallback]] = contextvars.ContextVar(
    "progress_callback", default=None
)

def set_progress_callback(callback: Optional[ProgressCallback]) -> contextvars.Token:
    """Registers the progress callback for the current context (one analysis job)."""
    return _progress_callback.set(callback)

def report_progress(stage: str, percent: float, message: str) -> None:
    """Reports pipeline progress (stage key, 0-100 percent, human-readable message)."""
    callback = _progress_callback.get()
    if callback:
        callback(stage, percent, message)

# Percent bands for each pipeline phase, used by report_progress() callers.
# Analysis gets the largest share because the 15 LLM calls dominate run time.
PROGRESS_EXTRACT = 5       # text extraction, link scraping, translation: 5 -> 15
PROGRESS_INDEX = 15        # chunking + keyword index: 15 -> 25
PROGRESS_EMBED = 25        # embedding batches: 25 -> 45
PROGRESS_STORE = 45        # writing vectors to Astra DB: 45 -> 55
PROGRESS_RETRIEVE = 55     # hybrid retrieval + reranking per category: 55 -> 65
PROGRESS_ANALYZE = 65      # one LLM call per risk category: 65 -> 98
PROGRESS_ANALYZE_END = 98

# --- Retrying model calls ---
# The hosted model endpoint rate-limits bursts of requests (HTTP 429) and occasionally
# times out or returns a 5xx error. These are retried with exponential back-off and
# jitter, honouring the server's Retry-After header when present. (The OpenAI client's
# own two quick retries happen inside each attempt.)
LLM_MAX_ATTEMPTS = 5
LLM_RETRY_BASE_DELAY = 2.0   # seconds; doubles each attempt: ~2, 4, 8, 16
LLM_RETRY_MAX_DELAY = 30.0
_RETRYABLE_ERRORS = (
    openai.RateLimitError, openai.APITimeoutError,
    openai.APIConnectionError, openai.InternalServerError,
)


def _retry_delay(attempt: int, error: Exception) -> float:
    """Back-off before the next attempt: the server's Retry-After if given, else exponential."""
    delay = LLM_RETRY_BASE_DELAY * 2 ** (attempt - 1)
    response = getattr(error, "response", None)
    if response is not None:
        try:
            delay = float(response.headers.get("retry-after"))
        except (TypeError, ValueError):
            pass
    return min(delay, LLM_RETRY_MAX_DELAY) * random.uniform(0.8, 1.2)


def describe_model_error(error: Exception) -> str:
    """Short, user-facing reason for a failed model call."""
    if isinstance(error, openai.RateLimitError):
        return "the model provider's rate limit was reached"
    if isinstance(error, openai.APITimeoutError):
        return "the model provider did not respond in time"
    if isinstance(error, (openai.APIConnectionError, openai.InternalServerError)):
        return "the model provider was unavailable"
    return "the model request failed"


async def call_with_retry(
    make_call: Callable[[], Awaitable[Any]], label: str,
    on_retry: Optional[Callable[[str, float], None]] = None,
) -> Any:
    """Runs make_call(), retrying transient model-provider errors with back-off.
    on_retry(reason, delay_seconds) is called before each wait. Re-raises the last
    error when all attempts fail; non-transient errors are raised immediately."""
    for attempt in range(1, LLM_MAX_ATTEMPTS + 1):
        try:
            return await make_call()
        except _RETRYABLE_ERRORS as e:
            if attempt == LLM_MAX_ATTEMPTS:
                raise
            delay = _retry_delay(attempt, e)
            reason = describe_model_error(e)
            print(f"⏳ {label}: {reason} (attempt {attempt}/{LLM_MAX_ATTEMPTS}); retrying in {delay:.1f}s")
            if on_retry:
                on_retry(reason, delay)
            await asyncio.sleep(delay)


def logtime(phase: str, start: float, last: float = None) -> float:
    """Logs the time elapsed since the start and the last checkpoint."""
    now = time.perf_counter()
    since_start = now - start
    log_message = f"⏱️ [{phase}] {since_start:.2f}s"
    if last:
        since_last = now - last
        log_message += f" (+{since_last:.2f}s since last)"
    print(log_message)
    return now

def generate_document_id(source: str) -> str:
    """
    Generates a stable, unique document ID from a URL or file path.
    Hashes the final ID to prevent excessive length.
    """
    if urlparse(source).scheme in ['http', 'https']:
        parsed = urlparse(source)
        base_id = parsed.path.strip("/").replace("/", "-") or "root"
        if parsed.query:
            query_string = urlencode(sorted(parse_qsl(parsed.query)))
            full_id = f"{base_id}?{query_string}"
        else:
            full_id = base_id
    else: # It's a file path
        full_id = os.path.basename(source)
    
    #MD5 Hash the document, for Deduplication Check
    hashed = hashlib.md5(full_id.encode()).hexdigest()[:8] 
    sanitized_base = re.sub(r'[^a-zA-Z0-9_-]', '', os.path.splitext(full_id)[0])
    return f"{sanitized_base}-{hashed}"


# --- SECTION 4: DATA EXTRACTION & PREPARATION ---

def extract_text_from_pdf(file_path: str) -> Tuple[str, int]:
    """Extracts all text and page count from a PDF file."""
    doc = fitz.open(file_path)
    full_text = "".join(page.get_text() for page in doc)
    num_pages = doc.page_count
    doc.close()
    return full_text, num_pages

def extract_text_from_pptx(file_path: str) -> Tuple[str, int]:
    """Extracts all text and slide count from a PPTX file."""
    prs = Presentation(file_path)
    full_text = []
    for slide in prs.slides:
        for shape in slide.shapes:
            if hasattr(shape, "text"):
                full_text.append(shape.text)
    return "\n".join(full_text), len(prs.slides)

def extract_text_from_docx(file_path: str) -> Tuple[str, int]:
    """Extracts all text and estimates page count from a DOCX file."""
    doc = Document(file_path)
    full_text = "\n".join([para.text for para in doc.paragraphs if para.text.strip()])
    para_count = len(doc.paragraphs)
    num_pages = max(1, para_count // 5)  # Heuristic for page count
    return full_text, num_pages

def extract_text_from_html(html_content: str) -> Tuple[str, int]:
    """Extracts clean text and estimates page count from HTML content."""
    soup = BeautifulSoup(html_content, "html.parser")
    # Removes Script, Style, NoScript, Header, Footer, and Nav Tags
    for tag in soup(["script", "style", "noscript", "header", "footer", "nav"]):
        tag.extract()
    text = soup.get_text(separator="\n", strip=True)
    num_pages = max(1, len(text.split()) // 300) # Heuristic for page count
    return text, num_pages

async def scrape_and_clean_url(session: aiohttp.ClientSession, url: str) -> str:
    """Asynchronously scrapes and cleans text content from a given URL."""
    try:
        async with session.get(url, timeout=aiohttp.ClientTimeout(total=15)) as response:
            response.raise_for_status()
            html = await response.text()
            clean_text, _ = extract_text_from_html(html)
            return clean_text
    except Exception as e:
        print(f"⚠️ Could not scrape URL {url}: {e}")
        return ""
    
def extract_text_from_excel(file_path: str) -> Tuple[str, int]:
    """Extracts text from all sheets of an Excel file."""
    xls = pd.ExcelFile(file_path)
    full_text = []
    for sheet_name in xls.sheet_names:
        df = pd.read_excel(xls, sheet_name=sheet_name, header=None)
        # Add a header for context and convert sheet to string
        sheet_text = f"--- Sheet: {sheet_name} ---\n{df.to_string(index=False)}"
        full_text.append(sheet_text)
    return "\n\n".join(full_text), len(xls.sheet_names)

async def extract_text_from_image_async(file_path: str, services: Dict[str, Any]) -> Tuple[str, int]:
    """Extracts text from an image using a NVIDIA vision-language model."""
    print("👁️ Extracting text from image using NVIDIA Vision model...")
    with open(file_path, "rb") as image_file:
        base64_image = base64.b64encode(image_file.read()).decode('utf-8')

    mime_type = "image/png" if file_path.lower().endswith(".png") else "image/jpeg"
    # The vision model reasons before answering, so max_tokens must leave room for
    # both the reasoning and the extracted text.
    response = await services["async_openai_client"].chat.completions.create(
        model=VISION_MODEL,
        messages=[
            {
                "role": "user",
                "content": [
                    {"type": "text", "text": "Extract all text from this image exactly as it appears. "
                                             "If no text is present, say nothing."},
                    {"type": "image_url", "image_url": {"url": f"data:{mime_type};base64,{base64_image}"}},
                ],
            }
        ],
        max_tokens=8192,
    )
    extracted_text = response.choices[0].message.content or ""
    return extracted_text, 1 # An image is considered a single page


# --- SECTION 5: CORE INDEXING COMPONENTS ---
from nltk.corpus import stopwords

# Create a set of standard English stopwords from the NLTK library.
# The try/except block will automatically download the list if it's not present.
try:
    NLTK_STOPWORDS = set(stopwords.words('english'))
except LookupError:
    print("Downloading NLTK stopwords list...")
    nltk.download('stopwords')
    NLTK_STOPWORDS = set(stopwords.words('english'))

print(f"✅ Standard NLTK stopword list initialized with {len(NLTK_STOPWORDS)} words.")



def simple_doc_type_classifier(text: str) -> str:
    """Classifies document type based on keywords for chunking strategy."""
    lowered = text.lower()
    if any(word in lowered for word in ["policy", "contract", "agreement", "legal"]):
        return "policy"
    elif any(word in lowered for word in ["research", "study", "technical", "scientific"]):
        return "scientific"
    elif any(word in lowered for word in ["story", "novel", "narrative", "literature"]):
        return "narrative"
    return "general"

def get_chunking_params(doc_type: str, num_pages: int) -> Tuple[int, int]:
    """Determines chunk size and overlap based on document type and length."""
    # This logic is kept as per the original script. It can be expanded.
    chunk_size = 1000
    chunk_overlap = 100
    # print(f" Using chunking params: size={chunk_size}, overlap={chunk_overlap} for type='{doc_type}'")
    return chunk_size, chunk_overlap

# Returns a list of chunks
def chunk_text(text: str, doc_type: str, num_pages: int) -> List[str]:
    """Splits text into chunks using a recursive character splitter."""
    chunk_size, chunk_overlap = get_chunking_params(doc_type, num_pages)
    # Initialize the recursive character text splitter
    splitter = RecursiveCharacterTextSplitter(
        chunk_size=chunk_size, 
        chunk_overlap=chunk_overlap
    )
    # Split the text into chunks
    return splitter.split_text(text)

_embedder = None
_embedder_lock = threading.Lock()   # one model, used by one thread at a time
# BGE models expect this prefix on search queries, but not on document passages.
QUERY_PREFIX = "Represent this sentence for searching relevant passages: "

def _embed(texts: List[str], input_type: str) -> List[List[float]]:
    global _embedder
    prefix = QUERY_PREFIX if input_type == "query" else ""
    with _embedder_lock:
        if _embedder is None:
            print(f"Loading embedding model {EMBEDDING_MODEL_LOCAL}...")
            _embedder = SentenceTransformer(EMBEDDING_MODEL_LOCAL)
        vectors = _embedder.encode(
            [prefix + t.replace('\n', ' ') for t in texts],
            batch_size=16, normalize_embeddings=True, show_progress_bar=False,
        )
    return vectors.tolist()

def get_embeddings_sync(
    texts: List[str], client: openai.OpenAI, input_type: str = "query"
) -> List[List[float]]:
    """Embeds texts locally. `client` is unused; kept so callers don't change."""
    return _embed(texts, input_type)

async def get_embeddings_batch_async(
    texts: List[str], client: openai.AsyncOpenAI,
    batch_size: int = 32, input_type: str = "passage",
    on_batch_done: Optional[Callable[[int, int], None]] = None
) -> List[List[float]]:
    """Embeds document chunks locally, in batches, off the event loop."""
    all_embeddings = []
    total = (len(texts) + batch_size - 1) // batch_size
    for n, i in enumerate(range(0, len(texts), batch_size), 1):
        all_embeddings.extend(await asyncio.to_thread(_embed, texts[i:i + batch_size], input_type))
        if on_batch_done:
            on_batch_done(n, total)
    return all_embeddings


def tokenize_for_indexing(text: str) -> List[str]:
    """
    Lowercases, tokenizes text, and removes standard NLTK stopwords for
    efficient and relevant keyword indexing.
    """
    tokens = re.findall(r'\w+', text.lower())
    # Filter out any token that is in our NLTK_STOPWORDS set
    return [token for token in tokens if token not in NLTK_STOPWORDS]


def build_and_store_inverted_index(
    document_id: str, chunks: List[str], keyword_collection
):
    """Builds an inverted index and stores it in Astra DB."""
    inverted_index = defaultdict(set)
    for i, chunk in enumerate(chunks):
        chunk_id = f"{document_id}-chunk-{i}"
        for token in tokenize_for_indexing(chunk):
            inverted_index[token].add(chunk_id)

    index_docs = [
        {
            "_id": f"{document_id}-{token}",
            "document_id": document_id,
            "token": token,
            "chunks": list(chunk_ids)
        }
        for token, chunk_ids in inverted_index.items()
    ]
    
    if index_docs:
        try:
            keyword_collection.insert_many(index_docs, ordered=False)
        except Exception as e:
            # If documents already exist from a previous partial run, that's fine
            print(f"ℹ️ Inverted index insert notice (may already exist): {e}")
    print(f"✅ Inverted index stored for {len(inverted_index)} unique tokens.")


# --- SECTION 6: FILE PROCESSING PIPELINES (with Redis check) ---

async def _process_and_index_document(
    document_id: str,
    text: str,
    num_pages: int,
    services: Dict[str, Any] #Passing services as a dictionary, containing all initialised clients
):
    """
    Internal function to handle the common processing steps and mark as
    processed in Redis upon success.
    """
    t0 = time.perf_counter()
    
    # 1. Chunk the text
    doc_type = simple_doc_type_classifier(text)
    chunks = chunk_text(text, doc_type, num_pages)
    if not chunks:
        print(f"⚠️ No chunks could be generated for '{document_id}'. Aborting.")
        return
    t1 = logtime(f"Split text into {len(chunks)} chunks", t0)
    report_progress("index", PROGRESS_INDEX, f"Split document into {len(chunks)} chunks, building keyword index")

    # 2. Build and store the inverted index (blocking Astra call -> worker thread)
    await asyncio.to_thread(build_and_store_inverted_index, document_id, chunks, services["keyword_index_collection"])
    t2 = logtime("Built inverted keyword index", t0, t1)

    # 3. Generate dense vector embeddings
    print(f"Embedding {len(chunks)} chunks...")
    report_progress("embed", PROGRESS_EMBED, f"Embedding {len(chunks)} chunks")

    def on_batch_done(done: int, total: int):
        span = PROGRESS_STORE - PROGRESS_EMBED
        report_progress("embed", PROGRESS_EMBED + span * done / total,
                        f"Embedding {len(chunks)} chunks ({done}/{total} batches done)")

    dense_embeddings = await get_embeddings_batch_async(
        chunks, services["async_openai_client"], on_batch_done=on_batch_done
    )
    t3 = logtime("Generated dense embeddings", t0, t2)
    report_progress("store", PROGRESS_STORE, "Saving vectors to Astra DB")
    
    # 4. Insert documents into vector collection
    documents_to_insert = [
        {
            "_id": f"{document_id}-chunk-{i}", "document_id": document_id,
            "text": chunk, "$vector": dense,
        }
        for i, (chunk, dense) in enumerate(zip(chunks, dense_embeddings))
    ]
    if documents_to_insert:
        try:
            await asyncio.to_thread(services["vector_collection"].insert_many, documents_to_insert, ordered=False)
        except Exception as e:
            print(f"ℹ️ Vector collection insert notice (may already exist): {e}")
    logtime("Inserted all chunks into Astra DB", t0, t3)
    
    # 5. Mark as processed in Redis on success by adding document_id in the PROCESSED_DOCS_KEY (Redis set)
    services["redis_conn"].sadd(PROCESSED_DOCS_KEY, document_id)
    print(f" Marked '{document_id}' as processed in Redis.")
    report_progress("store", PROGRESS_RETRIEVE, "Document indexed")
    
    print(f" Finished indexing '{document_id}' successfully.")
    print("-" * 50)

async def translate_if_needed_async(text: str, target_lang: str = "en") -> str:
    """Detects language and translates it to the target language if different, using the deep-translator library."""
    try:
        # Step 1: Detect the language of the input text.
        detected_lang = await asyncio.to_thread(detect, text)

        # Step 2: Check if translation is necessary.
        if detected_lang != target_lang:
            print(f"Detected language: {detected_lang}, translating to {target_lang}...")

            # Step 3: Perform the translation using the correct deep-translator syntax.
            translated_text = await asyncio.to_thread(
                GoogleTranslator(source='auto', target=target_lang).translate,
                text
            )

            # Step 4: Return the formatted, translated text.
            if translated_text:
                return f"\n\n--- AUTO TRANSLATION ({detected_lang} → {target_lang}) ---\n{translated_text}\n--- END TRANSLATION ---"
            else:
                return ""  # Return empty string if translation result is empty.
        else:
            # The text is already in the target language.
            return ""

    except Exception as e:
        print(f"⚠️ Language detection/translation failed: {e}")
        return ""


async def process_and_index_pdf(file_path: str, document_id: str, services: Dict[str, Any]):
    """Orchestrates the full processing pipeline for a PDF file, using a PRE-GENERATED document_id."""
    if services["redis_conn"].sismember(PROCESSED_DOCS_KEY, document_id):
        print(f"ℹ️ Document ID '{document_id}' (from PDF) already processed. Skipping.")
        return

    print(f"⚙️ Starting pipeline for PDF: {file_path} (ID: {document_id})")
    full_text, num_pages = extract_text_from_pdf(file_path)
    if not full_text.strip():
        print(f"⚠️ No text could be extracted from the PDF '{file_path}'. Aborting.")
        return

    found_urls = sorted(list(set(re.findall(r'https?://[^\s<>"]+|www\.[^\s<>"]+', full_text))))
    combined_text = full_text

    if found_urls:
        print(f"🔗 Found {len(found_urls)} unique URLs. Scraping...")
        async with aiohttp.ClientSession() as session:
            scraping_tasks = [scrape_and_clean_url(session, url) for url in found_urls]
            scraped_results = await asyncio.gather(*scraping_tasks)
            scraped_texts = [
                f"--- LINKED CONTENT FROM: {url} ---\n{text}\n--- END LINKED CONTENT ---"
                for url, text in zip(found_urls, scraped_results) if text
            ]
            if scraped_texts:
                combined_text += "\n\n" + "\n\n".join(scraped_texts)
                print(f"✅ Appended content from {len(scraped_texts)} URLs.")

    # 🔹 Automatic language detection & translation
    translation_context = await translate_if_needed_async(combined_text)
    if translation_context:
        combined_text += translation_context

    await _process_and_index_document(document_id, combined_text, num_pages, services)


async def process_and_index_docx(file_path: str, document_id: str, services: Dict[str, Any]):
    """Orchestrates the full processing pipeline for a DOCX file, using a PRE-GENERATED document_id."""
    if services["redis_conn"].sismember(PROCESSED_DOCS_KEY, document_id):
        print(f" Document ID '{document_id}' (from DOCX) already processed. Skipping.")
        return

    print(f"⚙️ Starting pipeline for DOCX: {file_path} (ID: {document_id})")
    full_text, num_pages = extract_text_from_docx(file_path)
    if not full_text.strip():
        print(f"⚠️ No text could be extracted from the DOCX '{file_path}'. Aborting.")
        return
    # 🔹 Automatic language detection & translation
    translation_context = await translate_if_needed_async(full_text)
    if translation_context:
        full_text += translation_context

    await _process_and_index_document(document_id, full_text, num_pages, services)


async def process_and_index_url(url: str, document_id: str, services: Dict[str, Any]):
    """Orchestrates the full processing pipeline for a web URL, using a PRE-GENERATED document_id."""
    if services["redis_conn"].sismember(PROCESSED_DOCS_KEY, document_id):
        print(f"ℹ️ Document ID '{document_id}' (from URL) already processed. Skipping.")
        return

    print(f"⚙️ Starting pipeline for URL: {url} (ID: {document_id})")
    async with aiohttp.ClientSession() as session:
        full_text = await scrape_and_clean_url(session, url)
    if not full_text:
        print(f" Could not retrieve or parse content from URL '{url}'. Aborting.")
        return

    num_pages = max(1, len(full_text.split()) // 300)

    # 🔹 Automatic language detection & translation
    translation_context = await translate_if_needed_async(full_text)
    if translation_context:
        full_text += translation_context

    await _process_and_index_document(document_id, full_text, num_pages, services)


async def process_and_index_pptx(file_path: str, document_id: str, services: Dict[str, Any]):
    """Orchestrates the full processing pipeline for a PPTX file."""
    if services["redis_conn"].sismember(PROCESSED_DOCS_KEY, document_id):
        print(f"ℹ️ Document ID '{document_id}' (from PPTX) already processed. Skipping.")
        return
    
    print(f"⚙️ Starting pipeline for PPTX: {file_path} (ID: {document_id})")
    full_text, num_pages = extract_text_from_pptx(file_path)
    if not full_text.strip():
        print(f"⚠️ No text could be extracted from the PPTX '{file_path}'. Aborting.")
        return
    # 🔹 Automatic language detection & translation
    translation_context = await translate_if_needed_async(full_text)
    if translation_context:
        full_text += translation_context

    await _process_and_index_document(document_id, full_text, num_pages, services)


async def process_and_index_excel(file_path: str, document_id: str, services: Dict[str, Any]):
    """Orchestrates the full processing pipeline for an Excel file."""
    if services["redis_conn"].sismember(PROCESSED_DOCS_KEY, document_id):
        print(f"ℹ️ Document ID '{document_id}' (from Excel) already processed. Skipping.")
        return
        
    print(f"⚙️ Starting pipeline for Excel: {file_path} (ID: {document_id})")
    full_text, num_sheets = extract_text_from_excel(file_path)
    if not full_text.strip():
        print(f"⚠️ No text could be extracted from the Excel file '{file_path}'. Aborting.")
        return
    # 🔹 Automatic language detection & translation
    translation_context = await translate_if_needed_async(full_text)
    if translation_context:
        full_text += translation_context

    await _process_and_index_document(document_id, full_text, num_sheets, services)

async def process_and_index_image(file_path: str, document_id: str, services: Dict[str, Any]):
    """Orchestrates the full processing pipeline for an image file."""
    if services["redis_conn"].sismember(PROCESSED_DOCS_KEY, document_id):
        print(f"ℹ️ Document ID '{document_id}' (from Image) already processed. Skipping.")
        return

    print(f"⚙️ Starting pipeline for Image: {file_path} (ID: {document_id})")
    full_text, num_pages = await extract_text_from_image_async(file_path, services)
    if not full_text.strip():
        print(f"⚠️ No text could be extracted from the Image file '{file_path}'. Aborting.")
        return

    # 🔹 Automatic language detection & translation
    translation_context = await translate_if_needed_async(full_text)
    if translation_context:
        full_text += translation_context

    await _process_and_index_document(document_id, full_text, num_pages, services)

async def process_and_index_zip(file_path: str, document_id: str, services: Dict[str, Any]):
    """Orchestrates the processing of a ZIP archive by processing its contents."""
    if services["redis_conn"].sismember(PROCESSED_DOCS_KEY, document_id):
        print(f"ℹ️ Document ID '{document_id}' (from ZIP) already processed. Skipping.")
        return

    print(f"⚙️ Starting pipeline for ZIP: {file_path} (ID: {document_id})")
    all_texts = []
    total_pages = 0

    with tempfile.TemporaryDirectory() as temp_dir:
        with zipfile.ZipFile(file_path, 'r') as zip_ref:
            zip_ref.extractall(temp_dir)
        
        print(f" Extracted {len(os.listdir(temp_dir))} files from zip archive.")
        for filename in os.listdir(temp_dir):
            extracted_file_path = os.path.join(temp_dir, filename)
            file_ext = os.path.splitext(filename)[-1].lower()
            text, pages = "", 0
            
            try:
                print(f"   -> Processing '{filename}'...")
                if file_ext == '.pdf':
                    text, pages = extract_text_from_pdf(extracted_file_path)
                elif file_ext == '.docx':
                    text, pages = extract_text_from_docx(extracted_file_path)
                elif file_ext == '.pptx':
                    text, pages = extract_text_from_pptx(extracted_file_path)
                elif file_ext in ['.xlsx', '.xls']:
                    text, pages = extract_text_from_excel(extracted_file_path)
                elif file_ext in ['.jpg', '.jpeg', '.png']:
                    # Image extraction is async, so we await it here.
                    text, pages = await extract_text_from_image_async(extracted_file_path, services)
                else:
                    print(f"   -> Unsupported file type '{file_ext}' in ZIP. Skipping.")
                    continue
                
                if text.strip():
                    all_texts.append(f"--- START CONTENT FROM: {filename} ---\n\n{text}\n\n--- END CONTENT FROM: {filename} ---")
                    total_pages += pages
            except Exception as e:
                print(f"   -> Error processing '{filename}' inside ZIP: {e}")

    if not all_texts:
        print(f"⚠️ No text could be extracted from any files in the ZIP '{file_path}'. Aborting.")
        return

    combined_text = "\n\n".join(all_texts)
    await _process_and_index_document(document_id, combined_text, total_pages, services)

## --- SECTION 7: HYBRID RETRIEVAL & RERANKING LOGIC ---

def _blocking_semantic_search(
    query: str, document_id: str, services: Dict[str, Any], k_semantic: int
) -> List[str]:
    """Performs a synchronous semantic vector search."""
    start_time = time.perf_counter()
    dense_embedding = get_embeddings_sync([query], services["sync_openai_client"])[0]
    t1 = logtime("[Semantic-Thread] Query Encoding", start_time)
    results = services["vector_collection"].find(
        sort={"$vector": dense_embedding}, limit=k_semantic, projection={"text": 1}, filter={"document_id": document_id}
    )
    contexts = [doc['text'] for doc in results if 'text' in doc]
    logtime(f"[Semantic-Thread] Astra Vector Search ({len(contexts)} candidates)", start_time, t1)
    return contexts

def _blocking_keyword_search(
    query: str, document_id: str, services: Dict[str, Any], k_keyword: int
) -> List[str]:
    """Performs an intelligent, ranked, and limited keyword search."""
    start_time = time.perf_counter()
    query_tokens = tokenize_for_indexing(query)
    if not query_tokens:
        logtime("[Keyword-Thread] No keywords left after stopword removal", start_time)
        return []
    
    keyword_ids = [f"{document_id}-{token}" for token in query_tokens]
    keyword_results = services["keyword_index_collection"].find(filter={"_id": {"$in": keyword_ids}})
    t1 = logtime(f"[Keyword-Thread] Inverted Index Lookup for {len(query_tokens)} keywords", start_time)

    chunk_scores = defaultdict(int)
    for doc in keyword_results:
        for chunk_id in doc.get("chunks", []):
            chunk_scores[chunk_id] += 1
            
    if not chunk_scores:
        logtime("[Keyword-Thread] No chunks found for keywords", start_time, t1)
        return []

    sorted_chunks = sorted(chunk_scores.items(), key=lambda item: item[1], reverse=True)
    top_chunk_ids = [chunk_id for chunk_id, score in sorted_chunks[:k_keyword]]
    
    context_docs = services["vector_collection"].find(filter={"_id": {"$in": top_chunk_ids}}, projection={"text": 1})
    
    text_map = {doc['_id']: doc['text'] for doc in context_docs}
    contexts = [text_map[chunk_id] for chunk_id in top_chunk_ids if chunk_id in text_map]
    
    logtime(f"[Keyword-Thread] Ranked & Retrieved top {len(contexts)} chunks", start_time, t1)
    return contexts

async def hybrid_retrieve_async(
    original_query: str, document_id: str, services: Dict[str, Any], k_semantic: int, k_keyword: int
) -> List[Tuple[str, str]]:
    """Asynchronously performs hybrid retrieval."""
    print(f"\nStarting parallel retrieval for query on '{document_id}'...")
    start_time = time.perf_counter()
    semantic_task = asyncio.to_thread(_blocking_semantic_search, original_query, document_id, services, k_semantic)
    keyword_task = asyncio.to_thread(_blocking_keyword_search, original_query, document_id, services, k_keyword)
    semantic_contexts, keyword_contexts = await asyncio.gather(semantic_task, keyword_task)
    t1 = logtime("[Main-Thread] Parallel retrieval tasks finished", start_time)

    context_source_map = {}
    for context in keyword_contexts: context_source_map[context] = 'keyword'
    for context in semantic_contexts:
        context_source_map[context] = 'both' if context in context_source_map else 'semantic'
    combined_results = list(context_source_map.items())
    
    print(f"🔎 Semantic: {len(semantic_contexts)}, Keyword: {len(keyword_contexts)}, Combined unique: {len(combined_results)}")
    logtime(f"[Main-Thread] Total retrieval for '{document_id}'", start_time, t1)
    return combined_results

def rerank_contexts_batch(
    queries: List[str], contexts_per_query: List[List[Tuple[str, str]]], services: Dict[str, Any],
    semantic_weight: float, keyword_weight: float, k_rerank: int
) -> List[List[str]]:
    """Performs batched reranking with weighted scores."""
    if not any(contexts_per_query): return [[] for _ in queries]
    t0 = time.perf_counter()
    all_pairs, all_sources = [], []
    contexts_counts = [len(contexts) for contexts in contexts_per_query]
    
    for query, contexts_with_sources in zip(queries, contexts_per_query):
        if contexts_with_sources:
            for context, source in contexts_with_sources:
                all_pairs.append([query, context])
                all_sources.append(source)
    if not all_pairs: return [[] for _ in queries]

    # Returns the relevant base score for each query-context pair
    print(f" Reranking {len(all_pairs)} query-context pairs...")
    base_scores = services["reranker_model"].predict(all_pairs, show_progress_bar=False, batch_size=128)
    
    # adjust the scores based on the source of the context
    adjusted_scores = []
    for score, source in zip(base_scores, all_sources):
        if source == 'semantic': adjusted_scores.append(score * semantic_weight)
        elif source == 'keyword': adjusted_scores.append(score * keyword_weight)
        elif source == 'both': adjusted_scores.append(score * (semantic_weight + keyword_weight))
        else: adjusted_scores.append(score)

    #Sort by adjusted Scores in descending order for each query
    #Returns top k_rerank contexts for each query
    final_reranked_contexts = []
    current_index = 0
    for count in contexts_counts:
        if count == 0:
            final_reranked_contexts.append([])
            continue
        query_pairs = all_pairs[current_index : current_index + count]
        query_adj_scores = adjusted_scores[current_index : current_index + count]
        original_contexts = [pair[1] for pair in query_pairs]
        reranked_results = sorted(zip(original_contexts, query_adj_scores), key=lambda x: x[1], reverse=True)
        final_chunks = [result[0] for result in reranked_results[:k_rerank]]
        final_reranked_contexts.append(final_chunks)
        current_index += count
            
    logtime(f"BATCH Weighted Reranking (top {k_rerank})", t0)
    return final_reranked_contexts



async def get_final_contexts_for_queries(
    queries: List[Tuple[str, str]], services: Dict[str, Any], semantic_weight: float,
    keyword_weight: float, k_semantic: int, k_keyword: int, k_rerank: int,
    on_query_done: Optional[Callable[[int, int], None]] = None
) -> List[List[str]]:
    """Orchestrates retrieval and dynamically decides whether to rerank.
    on_query_done(done, total) is called after each query's final contexts are ready."""
    retrieval_tasks = [hybrid_retrieve_async(query, doc_id, services, k_semantic, k_keyword) for query, doc_id in queries]
    all_candidate_contexts = await asyncio.gather(*retrieval_tasks)

    final_results = []
    # We check each query's results individually to decide if reranking is needed
    for i, candidate_contexts in enumerate(all_candidate_contexts):
        query, _ = queries[i]
        if on_query_done and i > 0:
            on_query_done(i, len(queries))

        # If there are fewer candidates than k_rerank, reranking is just extra overhead.
        if len(candidate_contexts) < k_rerank:
            print(f"Skipping reranker for query '{query[:30]}...': not enough candidates ({len(candidate_contexts)}).")
            final_results.append(list(dict.fromkeys([ctx[0] for ctx in candidate_contexts])))
            continue

        # Otherwise, for larger documents, proceed with reranking
        print(f"Reranking {len(candidate_contexts)} candidates for query '{query[:30]}...'")
        total_weight = semantic_weight + keyword_weight
        norm_semantic_weight, norm_keyword_weight = (0.5, 0.5) if total_weight == 0 else (semantic_weight / total_weight, keyword_weight / total_weight)
        
        # CrossEncoder inference is CPU-bound; run it off the event loop.
        reranked_batch = await asyncio.to_thread(
            rerank_contexts_batch,
            [query], [candidate_contexts], services,
            norm_semantic_weight, norm_keyword_weight, k_rerank
        )
        final_results.extend(reranked_batch)

    if on_query_done and queries:
        on_query_done(len(queries), len(queries))
    return final_results
# --- SECTION 8: LLM ANSWER GENERATION & FINAL ORCHESTRATION ---

async def get_llm_answer_async(query: str, context_chunks: List[str], services: Dict[str, Any]) -> str:
    """Generates a final answer using the LLM with a Chain-of-Thought prompt."""
    if not context_chunks:
        print(f"No context found for query: '{query}'. Returning default message.")
        return "Could not find relevant information in the document to answer this question."

    print(f"\n======================\n LLM Context for Question: {query}")
    log_context = "\n---\n".join(f"[Chunk {i+1}] {chunk[:250]}..." for i, chunk in enumerate(context_chunks))
    print(f"{log_context}\n======================\n")
    
    context = "\n\n---\n\n".join(context_chunks)
    prompt = f"""
    You are a highly precise, domain-agnostic professional assistant. Your task is to answer the user's question based *only* on the provided context.
    **Step 1: Internal Reasoning (Chain of Thought)**
    First, reason step-by-step to construct the answer based on the context.
    **Step 2: Final Answer Generation**
    Based on your reasoning, generate the final, concise answer as a single, clean paragraph.
    **CRITICAL RULES:**
    1.  **Strict Source Adherence**: Your answer must be explicitly supported by the context. If not, state that clearly.
    2.  **Language**: Answer in the language of the QUESTION.
    3.  **Special Case**: A query for a "secret token" requires you to provide only the token value.
    4.  When encountering puzzle type pdfs,estabish strong relationships between entitites and try to give a proper reasoning before giving your answer.The reasoning is for your understanding only.---
    **CONTEXT:**
    {context}
    ---
    **QUESTION:**
    {query}
    ---
    **FINAL ANSWER (as a single paragraph):**
    """
    try:
        start = time.perf_counter()
        response = await services["async_openai_client"].chat.completions.create(
            model=GENERATION_MODEL, messages=[{"role": "user", "content": prompt}], temperature=0.0
        )
        logtime("LLM answer generation", start)
        content = response.choices[0].message.content or ""
        return content.strip()
    except Exception as e:
        print(f"Error getting LLM answer for query '{query}': {e}")
        return "An error occurred while generating the answer."

async def get_llm_answers_in_batch(tasks: List[Tuple[str, List[str]]], services: Dict[str, Any]) -> List[str]:
    """Gets LLM answers for all (query, context) tuples in parallel."""
    async_tasks = [get_llm_answer_async(query, context, services) for query, context in tasks] #List of Coroutines to be executed
    return await asyncio.gather(*async_tasks) # Executes all coroutines in parallel and return the results in order

async def answer_queries(
    queries: List[Tuple[str, str]], services: Dict[str, Any], semantic_weight: float,
    keyword_weight: float, k_semantic: int, k_keyword: int, k_rerank: int
) -> List[str]:
    """Orchestrates the entire end-to-end RAG pipeline for a batch of queries."""
    final_contexts_per_query = await get_final_contexts_for_queries(
        queries=queries, services=services, semantic_weight=semantic_weight,
        keyword_weight=keyword_weight, k_semantic=k_semantic,
        k_keyword=k_keyword, k_rerank=k_rerank
    )
    llm_tasks = list(zip([q[0] for q in queries], final_contexts_per_query)) # list of (query, context) tuples for LLM
    return await get_llm_answers_in_batch(llm_tasks, services)


# --- SECTION 9: LEGAL RISK DETECTION FOR SPONSORSHIP AGREEMENTS ---

# Short keys mapped to full risk category queries.
RISK_CATEGORY_KEYS = {
    "termination": "What are the termination and cancellation clauses, penalties, and conditions under which either party can exit?",
    "exclusivity": "What are the exclusivity restrictions, non-compete obligations, and limitations on working with competitors?",
    "liability": "What are the indemnification, liability limitation, and insurance requirements?",
    "ip": "What are the intellectual property rights, brand usage terms, and content approval requirements?",
    "payment": "What are the payment terms, fee structures, royalties, revenue sharing, and financial penalties?",
    "performance": "What are the performance obligations, deliverables, milestones, and consequences of non-performance?",
    "dispute": "What are the dispute resolution, governing law, jurisdiction, and arbitration clauses?",
    "confidentiality": "What are the confidentiality, non-disclosure, and data protection obligations?",
    "renewal": "What are the renewal, auto-renewal, and amendment terms and conditions?",
    "morality": "What are the morality clauses, reputation protection terms, and grounds for immediate termination?",
    "compliance": "What are the anti-bribery, anti-corruption, sanctions, procurement, and regulatory compliance obligations?",
    "warranties": "What are the representations, warranties, disclaimers, and consequences of a breach of warranty?",
    "assignment": "What are the assignment, sub-licensing, change of control, and transfer of rights restrictions?",
    "force_majeure": "What are the force majeure, event cancellation, postponement, refund, and make-good provisions?",
    "post_termination": "What obligations survive termination, including removal of branding, sell-off periods, return of materials, and continued use of marks?",
}

# Reverse lookup: full query string -> short key
_QUERY_TO_KEY = {query: key for key, query in RISK_CATEGORY_KEYS.items()}

# The list of queries used for retrieval (derived from the mapping)
LEGAL_RISK_QUERIES = list(RISK_CATEGORY_KEYS.values())


async def _analyze_clauses_with_llm(
    context_chunks: List[str], services: Dict[str, Any], risk_category: str
) -> Optional[str]:
    """
    Sends retrieved clause contexts to the LLM for structured risk analysis.
    Returns the raw JSON string from the LLM, "[]" when there is nothing to analyse,
    or None when the model call failed even after retries (so callers can tell a
    failed category apart from a category with no risks).
    """
    if not context_chunks:
        return "[]"

    context = "\n\n---\n\n".join(context_chunks)
    prompt = f"""You are an expert legal risk analyst specializing in sponsorship and commercial agreements.

Your task: Analyze the contract excerpts below and identify risky, ambiguous, or harmful clauses that fall SPECIFICALLY under the risk category: "{risk_category}"

IMPORTANT SCOPE RULE: Only report clauses that are DIRECTLY relevant to "{risk_category}".
Do NOT include clauses from other risk categories even if they appear risky.
Stay tightly focused — a clause must clearly and primarily relate to "{risk_category}" to be included.

For EACH qualifying clause, provide a structured analysis. If no clauses are relevant to this specific category, return an empty JSON array.

**OUTPUT FORMAT** — respond ONLY with a valid JSON array, no markdown, no explanation outside the JSON:
[
  {{
    "clause_text": "The exact verbatim text of the risky clause as it appears in the contract",
    "risk_category": "{risk_category}",
    "risk_level": "high | medium | low",
    "explanation": "Precisely why this clause is risky under the '{risk_category}' category — reference the specific legal concern (e.g. no liability cap, no cure period, unilateral discretion)",
    "recommendation": "One specific, actionable negotiation change to address this exact risk"
  }}
]

**RISK LEVEL GUIDE:**
- "high"   = direct financial exposure, loss of key rights, or unilateral termination power
- "medium" = notable imbalance or ambiguity that warrants negotiation
- "low"    = minor drafting gap worth flagging but not critical

**WHAT NOT TO INCLUDE:**
- Clauses relevant to other risk categories (e.g. do not report IP clauses when category is "payment")
- Generic legal boilerplate that is standard and balanced
- Duplicate clauses already captured by another entry

**CONTRACT EXCERPTS:**
{context}

**JSON RESPONSE:**"""

    category_key = _QUERY_TO_KEY.get(risk_category, risk_category)

    def on_retry(reason: str, delay: float):
        # percent 0: the job keeps its current percentage and only shows the message
        report_progress("analyze", 0, f"Waiting {delay:.0f} s and retrying '{category_key}': {reason}")

    try:
        start = time.perf_counter()
        response = await call_with_retry(
            lambda: services["async_openai_client"].chat.completions.create(
                model=GENERATION_MODEL,
                messages=[{"role": "user", "content": prompt}],
                temperature=0.0,
            ),
            label=f"Risk analysis '{category_key}'", on_retry=on_retry,
        )
        logtime(f"Legal risk LLM analysis for '{risk_category[:40]}'", start)
        content = response.choices[0].message.content or ""
        return content.strip()
    except Exception as e:
        print(f"❌ Legal risk analysis failed for '{category_key}': {e}")
        return None


def parse_risk_json(raw: str) -> Any:
    """Parses the LLM's risk-analysis output (a JSON array, possibly wrapped in
    markdown fences or surrounding prose). Raises json.JSONDecodeError if unparseable."""
    cleaned = raw.strip()
    if "```" in cleaned:
        match = re.search(r'```(?:json)?\s*([\s\S]*?)\s*```', cleaned)
        if match:
            cleaned = match.group(1).strip()
    if not cleaned.startswith("[") and "[" in cleaned:
        cleaned = cleaned[cleaned.find("[") : cleaned.rfind("]") + 1]
    return json.loads(cleaned)


@dataclass
class RiskAnalysisResult:
    """Output of analyze_legal_risks.
    clauses: deduplicated risky clauses, sorted by severity.
    failed_categories: categories that could not be analysed, as
        {"category": key, "reason": text}; their risks may be missing from `clauses`."""
    clauses: List[Dict[str, Any]]
    failed_categories: List[Dict[str, str]] = field(default_factory=list)


async def analyze_legal_risks(
    document_id: str, services: Dict[str, Any],
    semantic_weight: float, keyword_weight: float,
    k_semantic: int, k_keyword: int, k_rerank: int
) -> RiskAnalysisResult:
    """
    Runs the full legal risk detection pipeline on an indexed document.
    Uses the existing hybrid retrieval + reranking pipeline with legal-risk-focused
    queries, then sends retrieved contexts through a specialized LLM prompt.
    Returns the structured risky clauses plus any categories that could not be
    analysed (model call failed after retries, or unreadable model output).
    """
    print(f"Starting legal risk analysis for document '{document_id}'...")
    t0 = time.perf_counter()

    # Step 1: Use hybrid retrieval + reranking for each risk query
    total_categories = len(LEGAL_RISK_QUERIES)
    report_progress("retrieve", PROGRESS_RETRIEVE,
                    f"Searching the contract for {total_categories} risk categories")

    def on_query_done(done: int, total: int):
        span = PROGRESS_ANALYZE - PROGRESS_RETRIEVE
        report_progress("retrieve", PROGRESS_RETRIEVE + span * done / total,
                        f"Retrieved and reranked clauses ({done}/{total} categories)")

    queries_with_doc = [(q, document_id) for q in LEGAL_RISK_QUERIES]
    final_contexts_per_query = await get_final_contexts_for_queries(
        queries=queries_with_doc, services=services,
        semantic_weight=semantic_weight, keyword_weight=keyword_weight,
        k_semantic=k_semantic, k_keyword=k_keyword, k_rerank=k_rerank,
        on_query_done=on_query_done
    )
    logtime("Legal risk retrieval complete", t0)

    # Step 2: Run LLM analysis in parallel for each risk category,
    # reporting progress as each category's call returns.
    report_progress("analyze", PROGRESS_ANALYZE, f"Analysing risks (0/{total_categories} categories)")
    analysed = 0

    async def analyze_and_report(contexts: List[str], query: str) -> Optional[str]:
        nonlocal analysed
        result = await _analyze_clauses_with_llm(contexts, services, query)
        analysed += 1
        span = PROGRESS_ANALYZE_END - PROGRESS_ANALYZE
        key = _QUERY_TO_KEY.get(query, query)
        last = f"could not analyse: {key}" if result is None else f"last finished: {key}"
        report_progress("analyze", PROGRESS_ANALYZE + span * analysed / total_categories,
                        f"Analysing risks ({analysed}/{total_categories} categories, {last})")
        return result

    analysis_tasks = [
        analyze_and_report(contexts, query)
        for query, contexts in zip(LEGAL_RISK_QUERIES, final_contexts_per_query)
    ] #List of Coroutines to be executed

    raw_results = await asyncio.gather(*analysis_tasks) # Executes all coroutines in parallel and return the results in order
    logtime("Legal risk LLM analysis complete", t0)

    # Step 3: Parse, merge, and deduplicate — clauses appearing in multiple
    # categories get a combined list of category keys instead of being dropped.
    clause_map = {}  # dedup_key -> clause dict (with risk_categories as list)
    failed_categories: List[Dict[str, str]] = []

    for query, raw in zip(LEGAL_RISK_QUERIES, raw_results):
        category_key = _QUERY_TO_KEY.get(query, query)
        if raw is None:
            failed_categories.append({"category": category_key,
                                      "reason": "the model provider could not be reached after several retries"})
            continue
        try:
            parsed = parse_risk_json(raw)
            if not isinstance(parsed, list):
                raise TypeError("model output is not a JSON array")
            for clause in parsed:
                if not isinstance(clause, dict):
                    continue
                dedup_key = clause.get("clause_text", "")[:100] #Extract first 100 characters of the clause text to unique identify clauses
                if not dedup_key:
                    continue
                if dedup_key in clause_map:
                    # Clause already seen — merge this category key into it
                    existing = clause_map[dedup_key]
                    if category_key not in existing["risk_categories"]:
                        existing["risk_categories"].append(category_key)
                    # Escalate risk level if the new one is higher
                    risk_priority = {"high": 0, "medium": 1, "low": 2}
                    new_level = clause.get("risk_level", "low")
                    if risk_priority.get(new_level, 3) < risk_priority.get(existing["risk_level"], 3):
                        existing["risk_level"] = new_level
                        existing["explanation"] = clause.get("explanation", existing["explanation"])
                        existing["recommendation"] = clause.get("recommendation", existing["recommendation"])
                else:
                    # First time seeing this clause — store with category as a list
                    clause_map[dedup_key] = {
                        "clause_text": clause.get("clause_text", ""),
                        "risk_categories": [category_key],
                        "risk_level": clause.get("risk_level", "low"),
                        "explanation": clause.get("explanation", ""),
                        "recommendation": clause.get("recommendation", ""),
                    }
        except (json.JSONDecodeError, TypeError) as e:
            print(f"⚠️ Could not parse LLM risk output for '{category_key}': {e}")
            failed_categories.append({"category": category_key,
                                      "reason": "the model's answer could not be read"})
            continue

    all_risky_clauses = list(clause_map.values())

    # Step 4: Sort by risk level (high > medium > low)
    risk_order = {"high": 0, "medium": 1, "low": 2}
    all_risky_clauses.sort(key=lambda c: risk_order.get(c.get("risk_level", "low"), 3))

    logtime(f"Legal risk analysis complete — {len(all_risky_clauses)} risky clauses found", t0)
    if failed_categories:
        print(f"⚠️ {len(failed_categories)} categories could not be analysed: "
              f"{', '.join(f['category'] for f in failed_categories)}")
    return RiskAnalysisResult(clauses=all_risky_clauses, failed_categories=failed_categories)