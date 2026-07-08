# CampusConnect — Full Campus Operating System

Full-stack app for any college/university: Lost & Found, shared Notes, and Skill Barter —
plus 6 AI-advanced features that help both students and teachers.

## 1. Setup

```bash
cd campusconnect
pip install -r requirements.txt
```

### Get a free Groq API key (2 min, powers all AI features)
1. https://console.groq.com/keys → sign up → create key
2. `export GROQ_API_KEY="your-key"` (Windows: `$env:GROQ_API_KEY="your-key"`)

### Email alerts (optional — login alerts + match notifications)
```bash
export EMAIL_ADDRESS="you@gmail.com"
export EMAIL_PASSWORD="gmail-app-password"   # from myaccount.google.com/apppasswords
```
Without either key, the app still runs fully in DEMO MODE (prints to console instead).

### Run
```bash
python app.py
```
Open **http://localhost:5000** → sign up (pick "Student" or "Teacher" role) → explore.

## 2. The 3 core modules

| Module | What it does |
|---|---|
| **Lost & Found** | Post lost/found items — TF-IDF similarity auto-checks new posts against the opposite list and emails a match alert |
| **Notes Sharing** | Upload notes per subject, upvote the best ones |
| **Skill Barter** | Post what you can teach / need help with, earn credits for helping others |

## 3. The 6 AI-advanced features

1. **AI Doubt Solver** (`/doubts`) — instant LLM explanation for any question, with a one-click "escalate to human tutor" that semantically matches you to the best-fit peer from Skill Barter profiles
2. **Ask-a-Subject RAG** (`/notes`) — ask a question and get an answer grounded in the *entire class's* shared notes for that subject, not just your own — same retrieval pattern as production RAG systems, applied at community scale
3. **AI Flashcard Generator** (`/notes`) — one click turns any shared note into 6 exam-ready Q&A flashcards
4. **Smart Skill-Matching** (`/skill-barter`) — ranks potential tutors/partners by semantic similarity between "what you need" and "what they can teach", not just exact keyword overlap
5. **PYQ Topic Predictor** (`/pyq-predictor`) — upload past papers, see which topics get tested most often, ranked by weighted frequency across all uploaded papers
6. **Teacher Pulse Dashboard** (`/pulse` to submit, `/teacher-pulse` to view) — students anonymously flag what's confusing them; teachers see aggregated top-confusion keywords per course, with zero identity ever attached to a submission

## 4. Why this design holds up in a viva

- **TF-IDF + cosine similarity** is the single technique reused across 4 different features
  (Lost & Found matching, notes retrieval, skill matching, PYQ topic ranking) — be ready to
  explain this as one deliberate reuse decision, not four separate hacks.
- **Anonymity is structural, not just promised**: `PulseFeedback` has no `user_id` column at
  all — it's impossible to trace a submission back to a student even by inspecting the
  database directly. This is a strong point to raise unprompted in a viva.
- **Credits system**: helping someone completes a `BarterRequest`, which atomically increments
  the helper's credits and decrements the requester's — a tiny but real economic model.
- **Graceful degradation**: every AI/email feature has a DEMO MODE fallback, so the whole app
  demos live even without API keys configured — good to mention if the wifi/API is flaky
  during your actual demo.

## 5. Likely viva questions

- **"Why TF-IDF instead of embeddings for matching?"** → Zero external API calls needed to
  index/match, instant, no cost — ideal at this scale. Explain you know the upgrade path
  (sentence-transformers + a vector DB) if the corpus grew large.
- **"How do you keep Pulse feedback anonymous while still letting a teacher trust it's real?"**
  → Trade-off to be upfront about: full anonymity means no way to filter spam by identity;
    a production version might rate-limit by session without storing identity.
- **"How does the Doubt Solver decide when to escalate?"** → It doesn't decide automatically —
  the student clicks "still stuck", which is an intentional design choice: the AI shouldn't
  silently judge itself as wrong, the human decides.
- **"What would you add with more time?"** → Push notifications, a review/rating system for
  Skill Barter helpers, embeddings-based matching once the corpus is large, moderation queue
  for Pulse submissions.

## Project structure
```
campusconnect/
├── app.py                 All routes across 9 pages / 3 core + 6 AI modules
├── models.py               User, LostFoundPost, NotePost, FlashcardSet, DoubtPost,
│                            SkillProfile, BarterRequest, PulseFeedback, PYQDoc
├── services.py              Shared AI: TF-IDF matching, LLM calls, topic extraction
├── mailer.py                 SMTP email helper
├── templates/                 9 Jinja2 pages
└── static/                     style.css + one JS file per module
```
