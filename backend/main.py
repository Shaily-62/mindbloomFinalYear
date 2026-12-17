import base64
import os
from pathlib import Path
from typing import List, Optional

import cv2
import httpx
import numpy as np
import tensorflow as tf
from dotenv import load_dotenv
from fastapi import FastAPI, Header, HTTPException
from fastapi.middleware.cors import CORSMiddleware
from pydantic import BaseModel
from supabase import create_client
from tensorflow.keras import layers

load_dotenv()

# Prevent HuggingFace from stalling trying to reach internet if model is cached
os.environ["HF_HUB_OFFLINE"] = "1"

# ---------- ML handwriting model + Grad-CAM graph ----------
BASE_DIR = Path(__file__).resolve().parent
MODEL_PATH = str(BASE_DIR / "char_model.keras")

IMG_SIZE = 64
CLASS_NAMES = ["Corrected", "Normal", "Reversal"]
REV = CLASS_NAMES.index("Reversal")
DATASET_DARK_INK = False
CONF_MIN, THRESHOLD, MIN_CHARS, LINE_HEIGHT = 0.60, 0.25, 5, 320

model = None
grad_model = None

try:
    if os.path.exists(MODEL_PATH):
        model = tf.keras.models.load_model(MODEL_PATH)
        last_conv = [l for l in model.layers if isinstance(l, layers.Conv2D)][-1]
        _in = tf.keras.Input((IMG_SIZE, IMG_SIZE, 1))
        _t, conv_out = _in, None
        for l in model.layers:
            if isinstance(l, tf.keras.Sequential):
                continue
            _t = l(_t)
            if l is last_conv:
                conv_out = _t
        grad_model = tf.keras.Model(_in, [conv_out, _t])
    else:
        print(f"Warning: Model file {MODEL_PATH} not found.")
except Exception as e:
    print(f"Warning: Could not load handwriting model: {e}")

def gradcam(crop):
    if grad_model is None:
        return np.zeros((IMG_SIZE, IMG_SIZE), dtype=np.float32)
    x = tf.convert_to_tensor(crop[None, ..., None].astype("float32"))
    with tf.GradientTape() as tape:
        co, preds = grad_model(x, training=False)
        score = preds[:, int(tf.argmax(preds[0]))]
    grads = tape.gradient(score, co)
    w = tf.reduce_mean(grads, axis=(1, 2))
    cam = tf.nn.relu(tf.reduce_sum(co * w[:, None, None, :], axis=-1))[0].numpy()
    cam = cv2.resize(cam, (IMG_SIZE, IMG_SIZE))
    return (cam - cam.min()) / (cam.max() - cam.min() + 1e-8)

def data_url(bgr):
    ok, buf = cv2.imencode(".png", bgr)
    return "data:image/png;base64," + base64.b64encode(buf).decode()

def prepare_line(arr):
    H, W = arr.shape
    bw = cv2.adaptiveThreshold(
        cv2.GaussianBlur(arr, (5, 5), 0),
        255,
        cv2.ADAPTIVE_THRESH_GAUSSIAN_C,
        cv2.THRESH_BINARY_INV,
        31,
        12,
    )
    hk = cv2.getStructuringElement(cv2.MORPH_RECT, (max(W // 8, 15), 1))
    rules = cv2.morphologyEx(cv2.dilate(bw, np.ones((1, 15), np.uint8)), cv2.MORPH_OPEN, hk)
    bw = cv2.subtract(bw, rules)

    n, lab, st, _ = cv2.connectedComponentsWithStats(bw)
    for i in range(1, n):
        x, y, w, h, a = st[i]
        touches_edge = x <= 0.02 * W or y <= 0.02 * H or x + w >= 0.98 * W or y + h >= 0.98 * H
        if touches_edge or h > 0.6 * H or w > 0.6 * W or a < 25:
            bw[lab == i] = 0

    ys, xs = np.where(bw > 0)
    if len(xs) == 0:
        return None
    pad = 12
    y0, y1 = max(ys.min() - pad, 0), min(ys.max() + pad, H)
    x0, x1 = max(xs.min() - pad, 0), min(xs.max() + pad, W)
    bw = bw[y0:y1, x0:x1]
    s = float(np.clip(LINE_HEIGHT / bw.shape[0], 0.6, 3.0))
    bw = cv2.resize(bw, None, fx=s, fy=s, interpolation=cv2.INTER_LINEAR)
    _, bw = cv2.threshold(bw, 127, 255, cv2.THRESH_BINARY)

    bw = cv2.morphologyEx(bw, cv2.MORPH_CLOSE, cv2.getStructuringElement(cv2.MORPH_RECT, (5, 15)))
    n, lab, st, _ = cv2.connectedComponentsWithStats(bw)
    for i in range(1, n):
        if st[i][4] < 150:
            bw[lab == i] = 0
    return bw

def split_wide(ink, boxes):
    if len(boxes) < 3:
        return boxes
    med = float(np.median([b[2] for b in boxes]))
    out = []
    for (x, y, w, h) in boxes:
        if w < 2.2 * med:
            out.append((x, y, w, h))
            continue
        col = np.convolve(ink[y:y+h, x:x+w].sum(axis=0).astype(float), np.ones(9) / 9, mode="same")
        parts = max(int(round(w / med)), 2)
        cuts = [0]
        for k in range(1, parts):
            c, r = int(k * w / parts), int(0.4 * med)
            lo, hi = max(c - r, cuts[-1] + 5), min(c + r, w - 5)
            cuts.append(lo + int(np.argmin(col[lo:hi])) if hi > lo else c)
        cuts.append(w)
        out += [(x + a, y, b - a, h) for a, b in zip(cuts[:-1], cuts[1:]) if b - a > 5]
    return sorted(out)

def to_crop(ink, box):
    x, y, w, h = box
    s = max(w, h) + 8
    sq = np.zeros((s, s), np.uint8)
    sq[(s-h)//2:(s-h)//2+h, (s-w)//2:(s-w)//2+w] = ink[y:y+h, x:x+w]
    c = cv2.resize(sq, (IMG_SIZE, IMG_SIZE))
    return 255 - c if DATASET_DARK_INK else c

def overlay(crop, cam):
    base = cv2.cvtColor(255 - crop if DATASET_DARK_INK else crop, cv2.COLOR_GRAY2BGR)
    heat = cv2.applyColorMap((cam * 255).astype(np.uint8), cv2.COLORMAP_JET)
    return data_url(cv2.resize(cv2.addWeighted(base, 0.55, heat, 0.45, 0), (128, 128),
                               interpolation=cv2.INTER_NEAREST))

def risk_band(rate, n_used, age):
    if n_used < MIN_CHARS:
        return "insufficient_data"
    level = "low" if rate < 0.15 else ("moderate" if rate <= 0.30 else "elevated")
    if age is not None and age < 8 and level == "elevated":
        level = "moderate"
    return level

def run_pipeline(raw_bytes, age=None):
    if model is None:
        raise HTTPException(500, "Character model not available")
    arr = cv2.imdecode(np.frombuffer(raw_bytes, np.uint8), cv2.IMREAD_GRAYSCALE)
    if arr is None:
        raise HTTPException(400, "Unreadable image")
    empty = {
        "risk_level": "no_characters",
        "n_detected": 0,
        "n_used": 0,
        "n_flagged": 0,
        "reversal_rate": 0.0,
        "characters": []
    }
    ink = prepare_line(arr)
    if ink is None:
        return empty

    n, _, st, _ = cv2.connectedComponentsWithStats(ink)
    boxes = [tuple(int(v) for v in st[i][:4]) for i in range(1, n) if st[i][4] >= 300]
    if boxes:
        tall = max(b[3] for b in boxes)
        boxes = [b for b in boxes if b[3] >= 0.2 * tall
                 and b[3] / max(b[2], 1) < 12 and b[2] / max(b[3], 1) < 3.0]
    boxes = split_wide(ink, sorted(boxes))
    if not boxes:
        return empty

    crops = np.array([to_crop(ink, b) for b in boxes])
    P = model.predict(crops[..., None].astype("float32"), verbose=0)
    PF = model.predict(np.ascontiguousarray(crops[:, :, ::-1])[..., None].astype("float32"), verbose=0)

    vis = cv2.cvtColor(255 - ink, cv2.COLOR_GRAY2BGR)
    chars = []
    for i, (b, c) in enumerate(zip(boxes, crops)):
        pred = int(P[i].argmax())
        unsure = bool(P[i][pred] < CONF_MIN)
        col = (150, 150, 150) if unsure else ((0, 0, 255) if pred == REV else (0, 160, 0))
        cv2.rectangle(vis, (b[0], b[1]), (b[0] + b[2], b[1] + b[3]), col, 2)
        cv2.putText(vis, str(i + 1), (b[0], max(14, b[1] - 4)), cv2.FONT_HERSHEY_SIMPLEX, 0.6, col, 2)
        chars.append({
            "index": i + 1,
            "box": list(b),
            "label": CLASS_NAMES[pred],
            "confidence": float(P[i][pred]),
            "uncertain": unsure,
            "p_reversal": float(P[i][REV]),
            "p_reversal_mirrored": float(PF[i][REV]),
            "mirrored_label": CLASS_NAMES[int(PF[i].argmax())],
            "gradcam": overlay(c, gradcam(c))
        })

    sure = [c for c in chars if not c["uncertain"]]
    flagged = [c for c in sure if c["label"] == "Reversal"]
    rate = len(flagged) / max(len(sure), 1)
    return {
        "risk_level": risk_band(rate, len(sure), age),
        "n_detected": len(chars),
        "n_used": len(sure),
        "n_flagged": len(flagged),
        "reversal_rate": rate,
        "annotated": data_url(vis),
        "characters": chars
    }

# ---------- RAG / Vector Store Setup ----------
DATA_DIR = BASE_DIR / "chatbotdata"
INDEX_DIR = BASE_DIR / "faiss_index"

vector_store = None
embeddings = None

def get_embeddings():
    global embeddings
    if embeddings is None:
        from langchain_community.embeddings import HuggingFaceEmbeddings
        embeddings = HuggingFaceEmbeddings(model_name="sentence-transformers/all-MiniLM-L6-v2")
    return embeddings

def init_vector_store():
    global vector_store
    from langchain_community.vectorstores import FAISS
    from langchain_community.document_loaders import PyPDFLoader, TextLoader
    from langchain_text_splitters import RecursiveCharacterTextSplitter

    emb = get_embeddings()

    # Load from disk cache if present
    if (INDEX_DIR / "index.faiss").exists():
        try:
            print("Loading vector store from disk cache...")
            vector_store = FAISS.load_local(str(INDEX_DIR), emb, allow_dangerous_deserialization=True)
            print("Vector store loaded successfully.")
            return vector_store
        except Exception as e:
            print(f"Failed to load cached FAISS index: {e}. Rebuilding...")

    docs = []
    if DATA_DIR.exists():
        for pdf_path in DATA_DIR.glob("*.pdf"):
            try:
                loader = PyPDFLoader(str(pdf_path))
                loaded_docs = loader.load()
                docs.extend(loaded_docs)
                print(f"Loaded {len(loaded_docs)} pages from {pdf_path.name}")
            except Exception as e:
                print(f"Error loading {pdf_path.name}: {e}")

        for txt_path in DATA_DIR.glob("*.txt"):
            try:
                loader = TextLoader(str(txt_path), encoding="utf-8")
                loaded_docs = loader.load()
                docs.extend(loaded_docs)
                print(f"Loaded text doc from {txt_path.name}")
            except Exception as e:
                print(f"Error loading {txt_path.name}: {e}")

    if not docs:
        print("No documents found in chatbotdata.")
        return None

    splitter = RecursiveCharacterTextSplitter(chunk_size=1000, chunk_overlap=200)
    chunks = splitter.split_documents(docs)
    print(f"Indexing {len(chunks)} chunks into FAISS...")
    vector_store = FAISS.from_documents(chunks, emb)

    try:
        INDEX_DIR.mkdir(parents=True, exist_ok=True)
        vector_store.save_local(str(INDEX_DIR))
        print("Vector store saved to disk cache.")
    except Exception as e:
        print(f"Could not cache vector store: {e}")

    return vector_store

# ---------- FastAPI Application ----------
app = FastAPI(title="MindBloom API & Dyslexia RAG Assistant")

frontend_origin = os.getenv("FRONTEND_ORIGIN", "http://localhost:5173")
app.add_middleware(
    CORSMiddleware,
    allow_origins=[frontend_origin, "http://localhost:5173", "http://127.0.0.1:5173", "*"],
    allow_credentials=True,
    allow_methods=["*"],
    allow_headers=["*"],
)

supabase_url = os.getenv("SUPABASE_URL")
supabase_key = os.getenv("SUPABASE_SERVICE_ROLE_KEY")
sb = create_client(supabase_url, supabase_key) if (supabase_url and supabase_key) else None

# Pydantic schemas
class Req(BaseModel):
    path: str
    age: Optional[int] = None

class ChatRequest(BaseModel):
    query: str
    child_context: Optional[dict] = None

class ChatResponse(BaseModel):
    answer: str
    sources: List[str] = []

@app.on_event("startup")
def on_startup():
    try:
        init_vector_store()
    except Exception as e:
        print(f"Vector store initialization deferred or failed: {e}")

@app.get("/health")
def health():
    return {
        "ok": True,
        "has_model": model is not None,
        "has_vector_store": vector_store is not None
    }

@app.post("/analyze")
def analyze(req: Req, authorization: str = Header(None)):
    if not sb:
        raise HTTPException(500, "Supabase client not configured")
    if not authorization or not authorization.startswith("Bearer "):
        raise HTTPException(401, "Missing token")
    try:
        user = sb.auth.get_user(authorization.split(" ", 1)[1]).user
    except Exception:
        raise HTTPException(401, "Invalid token")
    if user is None:
        raise HTTPException(401, "Invalid token")
    if not req.path.startswith(f"{user.id}/"):
        raise HTTPException(403, "Not your file")
    try:
        data = sb.storage.from_("handwriting").download(req.path)
        return run_pipeline(data, req.age)
    except HTTPException:
        raise
    except Exception as e:
        import traceback
        traceback.print_exc()
        raise HTTPException(500, f"Analysis error: {e}")

@app.post("/chat", response_model=ChatResponse)
def chat(req: ChatRequest):
    global vector_store
    if vector_store is None:
        try:
            init_vector_store()
        except Exception as e:
            print(f"Error on on-demand vector store init: {e}")

    # 1. Retrieve knowledge base context
    context_text = ""
    sources = []
    if vector_store is not None:
        try:
            docs = vector_store.similarity_search(req.query, k=4)
            context_text = "\n\n".join([doc.page_content for doc in docs])
            raw_sources = [Path(doc.metadata.get("source", "")).name for doc in docs if doc.metadata.get("source")]
            sources = list(dict.fromkeys([s for s in raw_sources if s]))
        except Exception as err:
            print(f"Similarity search error: {err}")

    # 2. Child analytics context (if provided by View Progress page)
    child_info_str = ""
    if req.child_context:
        c = req.child_context
        child_info_str = f"""
Current Child Learning Profile & Practice Stats:
- Child Name: {c.get('name', 'Child')}
- Age: {c.get('age', 'Unknown')}
- Grade: {c.get('grade', 'Unknown')}
- Behavioral Screening Band: {c.get('screeningBand', 'Not screened yet')}
- Overall Game Accuracy: {c.get('overallAccuracy', 'N/A')}%
- Total Practice Sessions: {c.get('totalSessions', '0')}
- Game 1 (Swamp Words) Hits: {c.get('swampHits', 0)}
- Game 2 (Desert Syllables) Hits: {c.get('desertHits', 0)}
- Key Screening Factors: {c.get('contributions', 'None')}
"""

    # 3. Construct system and user prompt
    system_prompt = (
        "You are 'MindBloom Assistant', a compassionate, knowledgeable pediatric educational "
        "and dyslexia specialist supporting parents. You help parents understand dyslexia, early signs, "
        "accommodations, phonological awareness, learning strategies, and their child's specific game progress.\n\n"
        "Tone and Formatting Instructions:\n"
        "- Be concise, direct, and reassuring. Keep answers concise (under 150-180 words).\n"
        "- Get straight to the key points without filler greetings or lengthy repetitive disclaimers.\n"
        "- NEVER output decorative horizontal divider lines (such as --- or ===) or strange ASCII characters.\n"
        "- Use clean, concise bullet points and bold text only for key concepts.\n"
        "- When relevant, draw upon the provided dyslexia handbook context.\n"
        "- If the parent asks about their child, use the child's learning profile to give specific, supportive insights.\n"
        "- Gently remind parents that educational games are screening tools and do not replace a formal medical diagnosis."
    )

    user_prompt = f"""Parent's Question: {req.query}

{child_info_str if child_info_str else ''}
Relevant Excerpts from Dyslexia Reference Guides & Handbooks:
{context_text if context_text else 'No specific excerpts retrieved.'}

Please provide a concise, clear, and reassuring response for the parent:"""

    # 4. Call Groq LLM API
    groq_key = os.getenv("GROQ_API_KEY") or os.getenv("groq_api")
    if not groq_key:
        raise HTTPException(500, "GROQ_API_KEY is not configured in backend .env")

    # Use llama-3.3-70b-versatile or fallback models
    models_to_try = ["openai/gpt-oss-20b", "llama-3.1-8b-instant"]
    last_error = None

    for m in models_to_try:
        try:
            with httpx.Client(timeout=30.0) as client:
                res = client.post(
                    "https://api.groq.com/openai/v1/chat/completions",
                    headers={
                        "Authorization": f"Bearer {groq_key}",
                        "Content-Type": "application/json"
                    },
                    json={
                        "model": m,
                        "messages": [
                            {"role": "system", "content": system_prompt},
                            {"role": "user", "content": user_prompt}
                        ],
                        "temperature": 0.3,
                        "max_tokens": 1024
                    }
                )
                if res.status_code == 200:
                    data = res.json()
                    answer = data["choices"][0]["message"]["content"].strip()
                    return ChatResponse(answer=answer, sources=sources)
                else:
                    last_error = f"Groq API error ({res.status_code}): {res.text}"
                    print(f"Error with model {m}: {last_error}")
        except Exception as e:
            last_error = str(e)
            print(f"Exception calling Groq with {m}: {e}")

    raise HTTPException(500, f"Failed to get response from Groq: {last_error}")
