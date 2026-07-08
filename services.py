import os
import re
import json
import requests
from sklearn.feature_extraction.text import TfidfVectorizer
from sklearn.metrics.pairwise import cosine_similarity

GROQ_API_KEY = os.environ.get("GROQ_API_KEY", "")
GROQ_URL = "https://api.groq.com/openai/v1/chat/completions"
GROQ_MODEL = "llama-3.3-70b-versatile"


# ---------- LLM ----------

def call_llm(system_prompt, user_prompt, temperature=0.4):
    """Calls Groq's LLM API. Falls back to a clear demo message if no key is set,
    so every AI feature still demos end-to-end without requiring setup."""
    if not GROQ_API_KEY:
        return ("[DEMO MODE - set GROQ_API_KEY to get real AI answers]\n\n"
                "Here's what would be sent to the model:\n"
                f"SYSTEM: {system_prompt}\n\nUSER: {user_prompt[:400]}...")

    try:
        resp = requests.post(
            GROQ_URL,
            headers={"Authorization": f"Bearer {GROQ_API_KEY}", "Content-Type": "application/json"},
            json={
                "model": GROQ_MODEL,
                "messages": [
                    {"role": "system", "content": system_prompt},
                    {"role": "user", "content": user_prompt},
                ],
                "temperature": temperature,
            },
            timeout=30,
        )
        resp.raise_for_status()
        return resp.json()["choices"][0]["message"]["content"]
    except Exception as e:
        return f"AI service error: {e}"


def generate_flashcards(note_title, note_content):
    system_prompt = (
        "You are an expert study-guide writer. Given study notes, produce exactly 6 "
        "concise question-answer flashcards covering the most exam-relevant points. "
        "Respond ONLY as a JSON array like: "
        '[{"q": "question text", "a": "answer text"}, ...] with no other text.'
    )
    user_prompt = f"Notes titled '{note_title}':\n\n{note_content[:3000]}"
    raw = call_llm(system_prompt, user_prompt, temperature=0.3)
    try:
        cleaned = re.sub(r"^```json|```$", "", raw.strip(), flags=re.MULTILINE).strip()
        cards = json.loads(cleaned)
        if isinstance(cards, list) and cards:
            return cards
    except Exception:
        pass
    return [{"q": "Flashcard generation unavailable right now", "a": raw[:300]}]


# ---------- TF-IDF matching (used for notes retrieval, skill matching, lost&found matching) ----------

def normalize(text):
    return re.sub(r"\s+", " ", (text or "").strip())


def rank_by_similarity(query, corpus_texts, top_k=5, min_score=0.05):
    """
    Returns list of (index, score) for the corpus_texts most similar to query,
    using TF-IDF + cosine similarity. Works for note chunks, skill-profile text,
    or lost/found descriptions — same underlying technique, different corpus.
    """
    corpus_texts = [normalize(t) for t in corpus_texts]
    if not corpus_texts or not any(corpus_texts):
        return []

    vectorizer = TfidfVectorizer(stop_words="english")
    try:
        tfidf_matrix = vectorizer.fit_transform(corpus_texts + [normalize(query)])
    except ValueError:
        return []  # empty vocabulary (e.g. all-stopword input)

    doc_vectors = tfidf_matrix[:-1]
    query_vector = tfidf_matrix[-1]
    scores = cosine_similarity(query_vector, doc_vectors).flatten()

    ranked = sorted(enumerate(scores), key=lambda x: x[1], reverse=True)
    return [(i, float(s)) for i, s in ranked[:top_k] if s >= min_score]


# ---------- chunking (for "Ask this subject" RAG over shared notes) ----------

def chunk_text(text, source_label, chunk_size=700, overlap=120):
    text = normalize(text)
    chunks = []
    start = 0
    while start < len(text):
        chunk = text[start:start + chunk_size].strip()
        if len(chunk) > 40:
            chunks.append({"text": chunk, "source": source_label})
        start += chunk_size - overlap
    return chunks


# ---------- topic frequency extraction (PYQ predictor) ----------

def extract_top_topics(texts, top_n=10):
    """
    Ranks the most tested keywords/phrases across a set of PYQ texts using
    summed TF-IDF weight — words that matter a lot across many papers rise
    to the top, generic filler words get filtered out automatically.
    """
    texts = [normalize(t) for t in texts if normalize(t)]
    if not texts:
        return []

    vectorizer = TfidfVectorizer(stop_words="english", ngram_range=(1, 2), max_features=200)
    try:
        matrix = vectorizer.fit_transform(texts)
    except ValueError:
        return []

    scores = matrix.sum(axis=0).A1
    terms = vectorizer.get_feature_names_out()
    ranked = sorted(zip(terms, scores), key=lambda x: x[1], reverse=True)
    max_score = ranked[0][1] if ranked else 1
    return [{"term": t, "weight": round(float(s) / max_score * 100, 1)} for t, s in ranked[:top_n]]


# ---------- lexicon sentiment (course ratings) — works fully offline, no API key needed ----------

_POSITIVE_WORDS = {
    "good", "great", "excellent", "amazing", "awesome", "love", "loved", "clear", "helpful",
    "engaging", "best", "easy", "fun", "informative", "supportive", "organized", "inspiring",
    "useful", "enjoyed", "fantastic", "wonderful", "brilliant", "patient", "practical",
}
_NEGATIVE_WORDS = {
    "bad", "worst", "boring", "confusing", "hate", "hated", "unclear", "disorganized",
    "useless", "difficult", "harsh", "unfair", "rushed", "unhelpful", "poor", "waste",
    "frustrating", "monotonous", "disappointing", "strict", "vague", "terrible",
}


def analyze_sentiment(text):
    """Lightweight lexicon-based sentiment so this works instantly without any API key."""
    words = re.findall(r"[a-z']+", (text or "").lower())
    pos = sum(1 for w in words if w in _POSITIVE_WORDS)
    neg = sum(1 for w in words if w in _NEGATIVE_WORDS)
    if pos > neg:
        return "positive"
    if neg > pos:
        return "negative"
    return "neutral"


# ---------- pairwise similarity (assignment similarity / plagiarism-style checker) ----------

def pairwise_similarity(labeled_texts, min_score=0.35):
    """
    labeled_texts: list of (label, text). Returns list of (label_a, label_b, score)
    for pairs whose TF-IDF cosine similarity is >= min_score, highest first.
    Same underlying technique as rank_by_similarity, run pairwise across the whole set.
    """
    texts = [normalize(t) for _, t in labeled_texts]
    if len(texts) < 2:
        return []
    vectorizer = TfidfVectorizer(stop_words="english")
    try:
        matrix = vectorizer.fit_transform(texts)
    except ValueError:
        return []
    sim = cosine_similarity(matrix)
    pairs = []
    n = len(labeled_texts)
    for i in range(n):
        for j in range(i + 1, n):
            score = float(sim[i][j])
            if score >= min_score:
                pairs.append((labeled_texts[i][0], labeled_texts[j][0], round(score * 100, 1)))
    return sorted(pairs, key=lambda x: x[2], reverse=True)


# ---------- AI mock test generator (PYQ topics + notes -> practice quiz) ----------

def generate_mock_test(subject, topics, notes_snippets):
    topic_str = ", ".join(t["term"] for t in topics[:8]) if topics else subject
    context = "\n\n".join(notes_snippets[:5])
    system_prompt = (
        "You are an exam-question writer. Using the given high-frequency topics and reference "
        "notes, write exactly 8 multiple-choice practice questions relevant to the subject. "
        "Respond ONLY as a JSON array like: "
        '[{"q": "question text", "options": ["A", "B", "C", "D"], "answer": "A"}, ...] '
        "with no other text."
    )
    user_prompt = f"Subject: {subject}\nHigh-frequency topics: {topic_str}\n\nReference notes:\n{context[:3000]}"
    raw = call_llm(system_prompt, user_prompt, temperature=0.4)
    try:
        cleaned = re.sub(r"^```json|```$", "", raw.strip(), flags=re.MULTILINE).strip()
        questions = json.loads(cleaned)
        if isinstance(questions, list) and questions:
            return questions
    except Exception:
        pass
    return [{"q": "Mock test generation unavailable right now", "options": [raw[:200]], "answer": ""}]


# ---------- career / elective recommender ----------

def recommend_career_paths(can_teach, needs_help_with, interests):
    system_prompt = (
        "You are a friendly campus career counsellor. Based on a student's skill profile, "
        "suggest 3 electives/specializations and 3 career paths that fit them well. For each, "
        "give a one-line reason. Keep it encouraging, concrete, and short."
    )
    user_prompt = (
        f"Can teach / strong at: {can_teach or 'not specified'}\n"
        f"Needs help with: {needs_help_with or 'not specified'}\n"
        f"Stated interests: {interests or 'not specified'}"
    )
    return call_llm(system_prompt, user_prompt, temperature=0.5)
