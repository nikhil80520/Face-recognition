from fastapi import FastAPI
from pydantic import BaseModel
from typing import List, Optional
import os
import sqlite3
import time
import logging
from google import genai
from dotenv import load_dotenv

# Load .env file (if present) so GEMINI_API_KEY can be set in development
load_dotenv()

# Import FAISS and Document with fallbacks and clear logging if missing
FAISS = None
Document = None

app = FastAPI()

logger = logging.getLogger('rag_service')
logging.basicConfig(level=logging.INFO)

class QueryRequest(BaseModel):
    query: str


# Try importing LangChain components with helpful fallbacks
try:
    from langchain.schema import Document
except Exception:
    Document = None

# FAISS
try:
    from langchain.vectorstores import FAISS
    FAISS = FAISS
except Exception:
    try:
        from langchain.vectorstores.faiss import FAISS
        FAISS = FAISS
    except Exception as e:
        logger.info('FAISS not available: %s', e)
        FAISS = None

# Chroma (fallback on Windows)
try:
    from langchain.vectorstores import Chroma
    CHROMA_AVAILABLE = True
except Exception:
    CHROMA_AVAILABLE = False


def _get_google_api_key() -> str | None:
    return os.environ.get('GEMINI_API_KEY') or os.environ.get('GOOGLE_API_KEY')


class GeminiEmbeddings:
    """Wrapper around Google GenAI client for embeddings.
    Implements `embed_documents` and `embed_query` to be compatible with LangChain calls.
    """
    def __init__(self, model: str = 'gemini-embedding-001'):
        self.model = model
        self.key = _get_google_api_key()
        if not self.key:
            raise EnvironmentError('GEMINI_API_KEY or GOOGLE_API_KEY not set')
        # Initialize genai client (reads env var by default as well)
        self.client = genai.Client()

    def embed_documents(self, texts: list) -> list:
        # genai supports batching; use embed_content with a list
        resp = self.client.models.embed_content(model=self.model, contents=texts)
        # resp.embeddings is expected to be a list of vectors
        return resp.embeddings

    def embed_query(self, text: str) -> list:
        out = self.embed_documents([text])
        return out[0]


def generate_with_gemini(prompt: str, model: str = 'gemini-2.5-flash') -> str:
    key = _get_google_api_key()
    if not key:
        raise EnvironmentError('GEMINI_API_KEY or GOOGLE_API_KEY not set')
    client = genai.Client()
    resp = client.models.generate_content(model=model, contents=prompt)
    # response may expose `text` or `candidates` depending on client version
    out = None
    if hasattr(resp, 'text') and resp.text:
        out = resp.text
    elif hasattr(resp, 'candidates') and resp.candidates:
        cand = resp.candidates[0]
        out = getattr(cand, 'output', None) or getattr(cand, 'content', None) or str(cand)
    else:
        # fallback to raw dict
        try:
            j = resp.to_dict()
            if 'candidates' in j and j['candidates']:
                out = j['candidates'][0].get('output') or j['candidates'][0].get('content')
            else:
                out = j.get('output') or j.get('content')
        except Exception:
            out = str(resp)
    return out or ''


def build_prompt_from_docs(docs_text: str, query: str, backend: str) -> str:
    """Construct a friendly prompt for the LLM, encouraging concise, friendly answers and source attribution."""
    system = (
        "You are a friendly, helpful assistant that answers questions about face registrations. "
        "Keep responses concise, personable, and clear. When possible, mention the source or timestamp of registrations."
    )
    if backend == 'vectorstore':
        prompt = (
            f"{system}\n\nHere are the retrieved registration records:\n{docs_text}\n\n"
            f"Question: {query}\n\nAnswer in a friendly tone (one or two sentences). If the answer references a person, include their name and optionally the registration timestamp."
        )
    elif backend == 'db_fallback':
        prompt = (
            f"{system}\n\nI have the following recent registration records:\n{docs_text}\n\n"
            f"Question: {query}\n\nAnswer in a friendly way (one or two sentences). If you can't answer confidently, say so politely."
        )
    else:
        prompt = f"{system}\n\nQuestion: {query}\n\nAnswer concisely and friendly."
    return prompt


# Paths
BASE_DIR = os.path.abspath(os.path.dirname(__file__))
# Assume face_recog DB is at ../face_recog/db/face_encodings.db
FACE_DB = os.path.abspath(os.path.join(BASE_DIR, '..', 'face_recog', 'db', 'face_encodings.db'))
INDEX_DIR = os.path.join(BASE_DIR, 'faiss_index')


def fetch_people_from_db() -> List[dict]:
    """Read registration metadata directly from face_recog sqlite DB.
    Returns list of dicts with keys: id, name, registered_at
    """
    if not os.path.exists(FACE_DB):
        logger.warning('Face DB not found at %s', FACE_DB)
        return []
    try:
        conn = sqlite3.connect(FACE_DB)
        cur = conn.cursor()
        # Try common table name 'person' used by SQLModel
        cur.execute("SELECT id, name, registered_at FROM person ORDER BY registered_at ASC")
        rows = cur.fetchall()
        conn.close()
        return [{'id': r[0], 'name': r[1], 'registered_at': r[2]} for r in rows]
    except Exception as e:
        logger.error('Error reading DB: %s', e)
        return []


@app.get('/health')
def health():
    return {'ok': True, 'face_db_exists': os.path.exists(FACE_DB)}


@app.post('/ingest')
def ingest():
    """Build or rebuild FAISS index from face registration metadata.
    """
    docs = []
    metadatas = []
    people = fetch_people_from_db()
    for p in people:
        text = f"Person ID: {p['id']}\nName: {p['name']}\nRegisteredAt: {p['registered_at']}"
        docs.append(text)
        metadatas.append({'id': p['id'], 'name': p['name'], 'registered_at': p['registered_at']})

    if not docs:
        return {'status': 'no_data', 'count': 0}

    # Build embeddings and vector index using Gemini/Google embeddings if configured
    emb = GeminiEmbeddings()
    # Ensure index dir exists
    if not os.path.exists(INDEX_DIR):
        os.makedirs(INDEX_DIR)

    # Prefer FAISS if available
    if FAISS is not None:
        try:
            vectorstore = FAISS.from_texts(docs, emb, metadatas=metadatas)
            vectorstore.save_local(INDEX_DIR)
            logger.info('Saved FAISS index with %d docs to %s', len(docs), INDEX_DIR)
            return {'status': 'ok', 'count': len(docs), 'backend': 'faiss'}
        except Exception as e:
            logger.exception('Failed to build FAISS index: %s', e)
            # fall through to try chroma

    # Try Chroma fallback
    if CHROMA_AVAILABLE:
        try:
            # Use Chroma persistence in INDEX_DIR
            vectorstore = Chroma.from_texts(docs, emb, metadatas=metadatas, persist_directory=INDEX_DIR)
            try:
                vectorstore.persist()
            except Exception:
                pass
            logger.info('Saved Chroma index with %d docs to %s', len(docs), INDEX_DIR)
            return {'status': 'ok', 'count': len(docs), 'backend': 'chroma'}
        except Exception as e:
            logger.exception('Failed to build Chroma index: %s', e)
            return {'status': 'error', 'error': str(e)}

    return {'status': 'error', 'error': 'no vectorstore available (install FAISS or chromadb)'}


def load_vectorstore() -> Optional[FAISS]:
    if not os.path.exists(INDEX_DIR) or not os.listdir(INDEX_DIR):
        logger.info('No index found at %s', INDEX_DIR)
        return None
    # Try load with GeminiEmbeddings if available, otherwise raise
    try:
        emb = GeminiEmbeddings()
        if FAISS is not None:
            try:
                vs = FAISS.load_local(INDEX_DIR, emb)
                return vs
            except Exception as e:
                logger.warning('FAISS load failed: %s', e)
        # Try Chroma
        if CHROMA_AVAILABLE:
            try:
                vs = Chroma(persist_directory=INDEX_DIR, embedding_function=emb.embed_query)
                return vs
            except Exception as e:
                logger.warning('Chroma load failed: %s', e)
        logger.error('No vectorstore could be loaded')
        return None
    except Exception as e:
        logger.exception('Failed to load index: %s', e)
        return None


@app.post('/query')
def query(req: QueryRequest):
    """Query the FAISS-backed retriever + LLM to answer registration-related questions.
    """
    vs = load_vectorstore()

    # If no vectorstore/index exists, fall back to building a small context from the DB
    if vs is None:
        logger.info('No vectorstore found; using DB fallback for query')
        people = fetch_people_from_db()
        if not people:
            return {'answer': '', 'message': 'No registration data available.'}
        # Use the most recent N entries as context
        last_n = people[-10:]
        docs_text = []
        for p in reversed(last_n):
            docs_text.append(f"ID: {p['id']} | Name: {p['name']} | RegisteredAt: {p['registered_at']}")
        joined = "\n".join(docs_text)
        prompt = f"You are provided with registration records:\n{joined}\n\nAnswer the question concisely. Question: {req.query}"
        try:
            answer = generate_with_gemini(prompt)
            return {'answer': answer, 'sources_count': len(last_n), 'backend': 'db_fallback'}
        except Exception as e:
            logger.exception('Fallback query failed: %s', e)
            return {'error': 'query_failed', 'message': str(e)}

    # Normal flow using retriever
    retriever = vs.as_retriever(search_kwargs={'k': 4})
    try:
        # Retrieve relevant documents
        docs: list[Document] = retriever.get_relevant_documents(req.query)
        joined = "\n\n---\n\n".join([d.page_content for d in docs])
        prompt = f"Use the following registration documents to answer the question.\n\n{joined}\n\nQuestion: {req.query}\nAnswer concisely and include source names if helpful."
        # Generate with Gemini / Google model
        answer = generate_with_gemini(prompt)
        return {'answer': answer, 'sources_count': len(docs), 'backend': 'vectorstore'}
    except Exception as e:
        logger.exception('Query failed: %s', e)
        return {'error': 'query_failed', 'message': str(e)}
