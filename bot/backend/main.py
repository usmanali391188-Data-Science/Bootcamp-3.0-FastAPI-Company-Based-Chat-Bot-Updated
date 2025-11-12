from fastapi import FastAPI, HTTPException
from pydantic import BaseModel
from fastapi.middleware.cors import CORSMiddleware
from bs4 import BeautifulSoup
from urllib.parse import urljoin, urlparse
from sentence_transformers import SentenceTransformer
from chromadb.utils import embedding_functions
import chromadb
import requests
import sqlite3
import pickle
import json
import os
import time



GEMINI_KEY = "YOUR_GEMINI_KEY_HERE"

if not GEMINI_KEY:
    raise ValueError("❌ Gemini API key missing. Please add it here.")


app = FastAPI(title="InsightBot Backend")

app.add_middleware(
    CORSMiddleware,
    allow_origins=["*"],
    allow_credentials=True,
    allow_methods=["*"],
    allow_headers=["*"],
)

DB_FILE = "data_store.db"
CHROMA_DIR = "vector_store"
PICKLE_DIR = "temp_pickles"
META_DIR = "meta_json"

os.makedirs(CHROMA_DIR, exist_ok=True)
os.makedirs(PICKLE_DIR, exist_ok=True)
os.makedirs(META_DIR, exist_ok=True)


embed_model = SentenceTransformer("all-MiniLM-L6-v2")
chroma_client = chromadb.PersistentClient(path=CHROMA_DIR)

def init_database():
    conn = sqlite3.connect(DB_FILE)
    cursor = conn.cursor()
    cursor.execute("""
        CREATE TABLE IF NOT EXISTS clients (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            name TEXT UNIQUE NOT NULL,
            website TEXT NOT NULL,
            data TEXT NOT NULL,
            created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP
        )
    """)
    conn.commit()
    conn.close()
    print("✅ Database initialized!")

def crawl_website(base_url: str, limit_pages: int = 10) -> str:
    headers = {"User-Agent": "Mozilla/5.0"}
    visited, to_visit, collected = set(), [base_url], []
    domain = urlparse(base_url).netloc

    while to_visit and len(visited) < limit_pages:
        current = to_visit.pop(0)
        if current in visited:
            continue
        try:
            res = requests.get(current, headers=headers, timeout=15, verify=False)
            if res.status_code != 200:
                continue
            soup = BeautifulSoup(res.content, "html.parser")
            for tag in soup(["script", "style", "nav", "footer", "header", "aside"]):
                tag.decompose()
            text = " ".join(soup.get_text(separator=" ", strip=True).split())
            if len(text) > 200:
                collected.append(f"[PAGE] {current}\n{text[:5000]}\n")
            visited.add(current)
            # Add links
            if len(visited) <= 3:
                for link in soup.find_all("a", href=True, limit=50):
                    href = urljoin(current, link["href"])
                    if urlparse(href).netloc == domain and href not in visited:
                        to_visit.append(href)
            time.sleep(1)
        except Exception:
            continue

    return "\n\n".join(collected) if collected else "⚠️ No usable content found."

def query_gemini(prompt: str) -> str:
    try:
        api_url = f"https://generativelanguage.googleapis.com/v1beta/models/gemini-2.0-flash:generateContent?key={GEMINI_KEY}"
        headers = {"Content-Type": "application/json"}
        payload = {"contents": [{"parts": [{"text": prompt}]}]}

        res = requests.post(api_url, headers=headers, json=payload, timeout=30)
        if res.status_code != 200:
            return f"Gemini Error {res.status_code}: {res.text}"

        data = res.json()
        return data.get("candidates", [{}])[0].get("content", {}).get("parts", [{}])[0].get("text", "").strip()

    except Exception as e:
        return f"❌ Gemini error: {str(e)}"

def get_collection(client_name: str):
    try:
        return chroma_client.get_or_create_collection(
            name=client_name.replace(" ", "_").lower(),
            embedding_function=embedding_functions.SentenceTransformerEmbeddingFunction(
                model_name="all-MiniLM-L6-v2"
            ),
        )
    except Exception:
        return None

def save_client_info(name: str, url: str, content: str):
    try:
        conn = sqlite3.connect(DB_FILE)
        cursor = conn.cursor()
        cursor.execute("INSERT OR REPLACE INTO clients (name, website, data) VALUES (?, ?, ?)", (name, url, content))
        conn.commit()
        conn.close()

        chunks = [content[i:i+1000] for i in range(0, len(content), 1000)]
        coll = get_collection(name)
        embeddings = embed_model.encode(chunks).tolist()
        metadata = [{"client": name, "url": url, "chunk_id": i, "sample": chunk[:200]} for i, chunk in enumerate(chunks)]

        pickle_file = os.path.join(PICKLE_DIR, f"{name}_info.pkl")
        with open(pickle_file, "wb") as f:
            pickle.dump({"embeddings": embeddings, "chunks": chunks, "metadata": metadata}, f)

        meta_file = os.path.join(META_DIR, f"{name}_meta.json")
        with open(meta_file, "w") as f:
            json.dump(metadata, f, indent=2)

        if coll:
            for i, (chunk, emb) in enumerate(zip(chunks, embeddings)):
                coll.add(documents=[chunk], embeddings=[emb], metadatas=[metadata[i]], ids=[f"{name}_chunk{i}"])
    except Exception:
        pass

def search_content(client_name: str, query: str, top_k=5):
    coll = get_collection(client_name)
    if not coll:
        return []
    q_emb = embed_model.encode(query).tolist()
    res = coll.query(query_embeddings=[q_emb], n_results=top_k)
    return res.get("documents", [[]])[0]

class ClientInput(BaseModel):
    name: str
    website: str

class QueryInput(BaseModel):
    client: str
    question: str

@app.get("/")
def home():
    return {"status": "InsightBot backend running!"}

@app.post("/api/register_client")
async def register_client(data: ClientInput):
    if not data.website.startswith(("http://", "https://")):
        raise HTTPException(status_code=400, detail="URL must start with http:// or https://")
    scraped = crawl_website(data.website)
    save_client_info(data.name, data.website, scraped)
    return {"status": "success", "message": f"{data.name} added!"}

@app.post("/api/query")
async def client_query(req: QueryInput):
    results = search_content(req.client, req.question)
    if not results:
        return {"answer": "Yeh maloomat client data mein nahi milin."}
    context = "\n\n".join(results)[:5000]  # Truncate to avoid huge prompt
    prompt = f"""
You are an assistant who answers only using the client's data.

DATA:
{context}

QUESTION: {req.question}

Rules:
- Answer using provided text only.
- If answer not found, say: "Yeh maloomat client data mein nahi milin."
- Keep it short, clear, and same language style as question.
"""
    reply = query_gemini(prompt)
    return {"answer": reply}

init_database()
print("🚀 Backend Ready! Run: uvicorn main:app --reload --port 5050")
