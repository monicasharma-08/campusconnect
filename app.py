import os
from dotenv import load_dotenv
load_dotenv()
import json
from datetime import datetime
from flask import Flask, request, jsonify, render_template, redirect, url_for, session, flash

from models import (db, User, LostFoundPost, NotePost, FlashcardSet, DoubtPost, SkillProfile,
                     BarterRequest, PulseFeedback, PYQDoc, Notification, AssignmentSubmission,
                     CourseRating, MockTest, StudyGroup, StudyGroupMember, MarketplaceItem,
                     CampusEvent, EventRSVP)
from services import (rank_by_similarity, chunk_text, call_llm, generate_flashcards, extract_top_topics,
                       analyze_sentiment, pairwise_similarity, generate_mock_test, recommend_career_paths)
from mailer import send_match_alert, send_login_alert

app = Flask(__name__)
app.secret_key = os.environ.get("SECRET_KEY", "dev-secret-change-me")
basedir = os.path.abspath(os.path.dirname(__file__))
app.config["SQLALCHEMY_DATABASE_URI"] = f"sqlite:///{os.path.join(basedir, 'campusconnect.db')}"
app.config["SQLALCHEMY_TRACK_MODIFICATIONS"] = False
db.init_app(app)


def login_required(view):
    def wrapped(*args, **kwargs):
        if "user_id" not in session:
            return redirect(url_for("login"))
        return view(*args, **kwargs)
    wrapped.__name__ = view.__name__
    return wrapped


def teacher_required(view):
    def wrapped(*args, **kwargs):
        if "user_id" not in session:
            return redirect(url_for("login"))
        user = User.query.get(session["user_id"])
        if user.role != "teacher":
            flash("This page is for teacher accounts only.", "error")
            return redirect(url_for("dashboard"))
        return view(*args, **kwargs)
    wrapped.__name__ = view.__name__
    return wrapped


def current_user():
    return User.query.get(session["user_id"]) if "user_id" in session else None


def notify(user_id, text, link=None):
    db.session.add(Notification(user_id=user_id, text=text, link=link))
    db.session.commit()


# ============ AUTH ============

@app.route("/signup", methods=["GET", "POST"])
def signup():
    if request.method == "POST":
        email = request.form["email"].strip().lower()
        name = request.form["name"].strip()
        password = request.form["password"]
        role = request.form.get("role", "student")

        if User.query.filter_by(email=email).first():
            flash("An account with that email already exists.", "error")
            return redirect(url_for("signup"))

        user = User(email=email, name=name, role=role)
        user.set_password(password)
        db.session.add(user)
        db.session.commit()
        db.session.add(SkillProfile(user_id=user.id))
        db.session.commit()

        session["user_id"] = user.id
        session["user_role"] = user.role
        flash("Welcome to CampusConnect!", "success")
        return redirect(url_for("dashboard"))

    return render_template("signup.html")


@app.route("/login", methods=["GET", "POST"])
def login():
    if request.method == "POST":
        email = request.form["email"].strip().lower()
        password = request.form["password"]
        user = User.query.filter_by(email=email).first()
        if not user or not user.check_password(password):
            flash("Invalid email or password.", "error")
            return redirect(url_for("login"))
        session["user_id"] = user.id
        session["user_role"] = user.role
        send_login_alert(user.email, user.name)
        flash("Logged in.", "success")
        return redirect(url_for("dashboard"))
    return render_template("login.html")


@app.route("/logout")
def logout():
    session.clear()
    return redirect(url_for("login"))


@app.route("/")
def home():
    return redirect(url_for("dashboard") if "user_id" in session else url_for("login"))


@app.route("/dashboard")
@login_required
def dashboard():
    return render_template("dashboard.html", user=current_user())


# ============ MODULE 1: LOST & FOUND (+ AI auto-matching) ============

@app.route("/lost-found")
@login_required
def lost_found_page():
    posts = LostFoundPost.query.filter_by(resolved=False).order_by(LostFoundPost.created_at.desc()).all()
    return render_template("lost_found.html", posts=posts)


@app.route("/api/lost-found", methods=["POST"])
@login_required
def create_lost_found():
    data = request.get_json()
    kind = data.get("kind")
    title = data.get("title", "").strip()
    description = data.get("description", "").strip()
    location = data.get("location", "").strip()
    if kind not in ("lost", "found") or not title:
        return jsonify({"error": "kind and title are required"}), 400

    post = LostFoundPost(user_id=session["user_id"], kind=kind, title=title,
                         description=description, location=location)
    db.session.add(post)
    db.session.commit()

    # AI auto-matching: compare against opposite-kind open posts
    opposite_kind = "lost" if kind == "found" else "found"
    candidates = LostFoundPost.query.filter_by(kind=opposite_kind, resolved=False).all()
    corpus = [f"{c.title} {c.description} {c.location}" for c in candidates]
    query = f"{title} {description} {location}"
    matches = rank_by_similarity(query, corpus, top_k=3, min_score=0.15)

    matched_posts = []
    for idx, score in matches:
        matched = candidates[idx]
        matched_posts.append({"id": matched.id, "title": matched.title, "score": round(score * 100, 1)})
        send_match_alert(matched.user.email, matched.user.name, title)
        notify(matched.user_id, f"Possible match found for your \"{matched.title}\" post", "/lost-found")

    return jsonify({
        "id": post.id, "title": post.title, "kind": post.kind,
        "matches": matched_posts,
    })


@app.route("/api/lost-found/<int:post_id>/resolve", methods=["POST"])
@login_required
def resolve_lost_found(post_id):
    post = LostFoundPost.query.filter_by(id=post_id, user_id=session["user_id"]).first()
    if not post:
        return jsonify({"error": "Not found"}), 404
    post.resolved = True
    db.session.commit()
    return jsonify({"message": "Marked resolved"})


# ============ MODULE 2: NOTES SHARING + "Ask This Subject" RAG + AI Flashcards ============

@app.route("/notes")
@login_required
def notes_page():
    subjects = [row[0] for row in db.session.query(NotePost.subject).distinct().all()]
    notes = NotePost.query.order_by(NotePost.upvotes.desc()).all()
    return render_template("notes.html", notes=notes, subjects=subjects)


@app.route("/api/notes", methods=["POST"])
@login_required
def upload_note():
    data = request.get_json()
    subject = data.get("subject", "").strip()
    title = data.get("title", "").strip()
    content = data.get("content", "").strip()
    if not subject or not title or not content:
        return jsonify({"error": "subject, title and content are required"}), 400

    note = NotePost(user_id=session["user_id"], subject=subject, title=title, content=content)
    db.session.add(note)
    db.session.commit()
    return jsonify({"id": note.id, "title": note.title, "subject": note.subject})


@app.route("/api/notes/<int:note_id>/upvote", methods=["POST"])
@login_required
def upvote_note(note_id):
    note = NotePost.query.get_or_404(note_id)
    note.upvotes += 1
    db.session.commit()
    return jsonify({"upvotes": note.upvotes})


@app.route("/api/notes/ask", methods=["POST"])
@login_required
def ask_subject():
    data = request.get_json()
    subject = data.get("subject", "").strip()
    question = data.get("question", "").strip()
    if not subject or not question:
        return jsonify({"error": "subject and question required"}), 400

    notes = NotePost.query.filter_by(subject=subject).all()
    if not notes:
        return jsonify({"answer": f"No notes uploaded yet for {subject}. Be the first to add some!", "sources": []})

    all_chunks = []
    for note in notes:
        all_chunks.extend(chunk_text(note.content, note.title))

    corpus = [c["text"] for c in all_chunks]
    matches = rank_by_similarity(question, corpus, top_k=4, min_score=0.03)
    if not matches:
        return jsonify({"answer": "Couldn't find anything relevant in the shared notes for this subject yet.", "sources": []})

    context = "\n\n---\n\n".join(f"(From: {all_chunks[i]['source']})\n{all_chunks[i]['text']}" for i, _ in matches)
    system_prompt = (
        "You are a helpful study assistant answering from a class's collectively shared "
        "notes. Answer ONLY using the provided context. If it's not covered, say so honestly."
    )
    answer = call_llm(system_prompt, f"CONTEXT:\n{context}\n\nQUESTION: {question}")
    sources = list({all_chunks[i]["source"] for i, _ in matches})
    return jsonify({"answer": answer, "sources": sources})


@app.route("/api/notes/<int:note_id>/flashcards", methods=["POST"])
@login_required
def make_flashcards(note_id):
    note = NotePost.query.get_or_404(note_id)
    cards = generate_flashcards(note.title, note.content)
    fc = FlashcardSet(note_id=note.id, cards_json=json.dumps(cards))
    db.session.add(fc)
    db.session.commit()
    return jsonify({"id": fc.id, "cards": cards})


# ============ MODULE 3: AI DOUBT SOLVER (+ escalation to human tutor) ============

@app.route("/doubts")
@login_required
def doubts_page():
    doubts = DoubtPost.query.filter_by(user_id=session["user_id"]).order_by(DoubtPost.created_at.desc()).all()
    return render_template("doubts.html", doubts=doubts)


@app.route("/api/doubts", methods=["POST"])
@login_required
def post_doubt():
    data = request.get_json()
    subject = data.get("subject", "").strip()
    question = data.get("question", "").strip()
    if not subject or not question:
        return jsonify({"error": "subject and question required"}), 400

    system_prompt = (
        f"You are a patient, clear tutor helping a student with {subject}. Explain step by "
        "step in a way a student can follow. Keep it focused and exam-relevant."
    )
    answer = call_llm(system_prompt, question)

    doubt = DoubtPost(user_id=session["user_id"], subject=subject, question=question, ai_answer=answer)
    db.session.add(doubt)
    db.session.commit()
    return jsonify({"id": doubt.id, "answer": answer})


@app.route("/api/doubts/<int:doubt_id>/escalate", methods=["POST"])
@login_required
def escalate_doubt(doubt_id):
    doubt = DoubtPost.query.get_or_404(doubt_id)
    doubt.escalated = True
    db.session.commit()

    profiles = SkillProfile.query.filter(SkillProfile.user_id != session["user_id"]).all()
    corpus = [p.can_teach for p in profiles]
    matches = rank_by_similarity(doubt.subject, corpus, top_k=3, min_score=0.05)

    suggestions = []
    for idx, score in matches:
        profile = profiles[idx]
        suggestions.append({
            "user_id": profile.user.id, "name": profile.user.name,
            "can_teach": profile.can_teach, "score": round(score * 100, 1),
        })
    return jsonify({"suggested_tutors": suggestions})


# ============ MODULE 4: SKILL BARTER (semantic matching + credits) ============

@app.route("/skill-barter")
@login_required
def skill_barter_page():
    profile = SkillProfile.query.filter_by(user_id=session["user_id"]).first()
    requests_for_me = BarterRequest.query.filter_by(helper_id=session["user_id"], status="pending").all()
    my_requests = BarterRequest.query.filter_by(requester_id=session["user_id"]).order_by(BarterRequest.created_at.desc()).all()
    return render_template("skill_barter.html", profile=profile, requests_for_me=requests_for_me,
                           my_requests=my_requests, user=current_user())


@app.route("/api/skill-profile", methods=["POST"])
@login_required
def update_skill_profile():
    data = request.get_json()
    profile = SkillProfile.query.filter_by(user_id=session["user_id"]).first()
    profile.can_teach = data.get("can_teach", "").strip()
    profile.needs_help_with = data.get("needs_help_with", "").strip()
    db.session.commit()
    return jsonify({"message": "Profile updated"})


@app.route("/api/skill-matches")
@login_required
def skill_matches():
    my_profile = SkillProfile.query.filter_by(user_id=session["user_id"]).first()
    if not my_profile or not my_profile.needs_help_with:
        return jsonify({"matches": []})

    others = SkillProfile.query.filter(SkillProfile.user_id != session["user_id"]).filter(SkillProfile.can_teach != "").all()
    corpus = [p.can_teach for p in others]
    matches = rank_by_similarity(my_profile.needs_help_with, corpus, top_k=5, min_score=0.03)

    results = []
    for idx, score in matches:
        p = others[idx]
        results.append({"user_id": p.user.id, "name": p.user.name, "can_teach": p.can_teach,
                         "match_score": round(score * 100, 1)})
    return jsonify({"matches": results})


@app.route("/api/barter-request", methods=["POST"])
@login_required
def create_barter_request():
    data = request.get_json()
    helper_id = data.get("helper_id")
    skill = data.get("skill", "").strip()
    if not helper_id or not skill:
        return jsonify({"error": "helper_id and skill required"}), 400

    req = BarterRequest(requester_id=session["user_id"], helper_id=helper_id, skill=skill)
    db.session.add(req)
    db.session.commit()
    notify(int(helper_id), f"{current_user().name} wants help with {skill}", "/skill-barter")
    return jsonify({"id": req.id, "message": "Request sent"})


@app.route("/api/barter-request/<int:req_id>/complete", methods=["POST"])
@login_required
def complete_barter(req_id):
    req = BarterRequest.query.filter_by(id=req_id, helper_id=session["user_id"]).first()
    if not req:
        return jsonify({"error": "Not found"}), 404
    req.status = "completed"
    helper = User.query.get(req.helper_id)
    requester = User.query.get(req.requester_id)
    helper.credits += 1
    requester.credits = max(0, requester.credits - 1)
    db.session.commit()
    notify(requester.id, f"{helper.name} marked your {req.skill} help session as completed", "/skill-barter")
    return jsonify({"message": "Marked completed, 1 credit transferred"})


# ============ MODULE 5: PYQ TOPIC PREDICTOR ============

@app.route("/pyq-predictor")
@login_required
def pyq_predictor_page():
    subjects = [row[0] for row in db.session.query(PYQDoc.subject).distinct().all()]
    return render_template("pyq_predictor.html", subjects=subjects)


@app.route("/api/pyq", methods=["POST"])
@login_required
def upload_pyq():
    data = request.get_json()
    subject = data.get("subject", "").strip()
    raw_text = data.get("raw_text", "").strip()
    if not subject or not raw_text:
        return jsonify({"error": "subject and raw_text required"}), 400

    doc = PYQDoc(user_id=session["user_id"], subject=subject, raw_text=raw_text)
    db.session.add(doc)
    db.session.commit()
    return jsonify({"message": "Added to predictor corpus"})


@app.route("/api/pyq/topics")
@login_required
def pyq_topics():
    subject = request.args.get("subject", "").strip()
    docs = PYQDoc.query.filter_by(subject=subject).all()
    if not docs:
        return jsonify({"topics": []})
    topics = extract_top_topics([d.raw_text for d in docs], top_n=12)
    return jsonify({"topics": topics, "papers_analyzed": len(docs)})


# ============ MODULE 6: TEACHER PULSE DASHBOARD ============

@app.route("/pulse", methods=["GET"])
@login_required
def pulse_submit_page():
    courses = [row[0] for row in db.session.query(PulseFeedback.course).distinct().all()]
    return render_template("pulse.html", courses=courses)


@app.route("/api/pulse", methods=["POST"])
@login_required
def submit_pulse():
    data = request.get_json()
    course = data.get("course", "").strip()
    confusion_text = data.get("confusion_text", "").strip()
    if not course or not confusion_text:
        return jsonify({"error": "course and confusion_text required"}), 400
    # intentionally not storing user_id anywhere in this flow — stays anonymous
    db.session.add(PulseFeedback(course=course, confusion_text=confusion_text))
    db.session.commit()
    return jsonify({"message": "Thanks — submitted anonymously."})


@app.route("/teacher-pulse")
@teacher_required
def teacher_pulse_page():
    courses = [row[0] for row in db.session.query(PulseFeedback.course).distinct().all()]
    return render_template("teacher_pulse.html", courses=courses)


@app.route("/api/teacher-pulse/insights")
@teacher_required
def teacher_pulse_insights():
    course = request.args.get("course", "").strip()
    entries = PulseFeedback.query.filter_by(course=course).order_by(PulseFeedback.created_at.desc()).all()
    if not entries:
        return jsonify({"top_confusion_topics": [], "recent_submissions": []})

    topics = extract_top_topics([e.confusion_text for e in entries], top_n=8)
    recent = [{"text": e.confusion_text, "at": e.created_at.strftime("%b %d, %H:%M")} for e in entries[:15]]
    return jsonify({"top_confusion_topics": topics, "recent_submissions": recent, "total_submissions": len(entries)})


# ============ NOTIFICATIONS (bell/inbox) ============

@app.route("/api/notifications")
@login_required
def get_notifications():
    notes = Notification.query.filter_by(user_id=session["user_id"]).order_by(Notification.created_at.desc()).limit(20).all()
    unread = Notification.query.filter_by(user_id=session["user_id"], is_read=False).count()
    return jsonify({
        "unread": unread,
        "notifications": [{"id": n.id, "text": n.text, "link": n.link, "is_read": n.is_read,
                            "at": n.created_at.strftime("%b %d, %H:%M")} for n in notes],
    })


@app.route("/api/notifications/read-all", methods=["POST"])
@login_required
def mark_notifications_read():
    Notification.query.filter_by(user_id=session["user_id"], is_read=False).update({"is_read": True})
    db.session.commit()
    return jsonify({"message": "ok"})


# ============ MODULE 7: LEADERBOARD + BADGES ============

def badges_for(completed_count):
    badges = []
    if completed_count >= 1:
        badges.append("🌱 First Help")
    if completed_count >= 5:
        badges.append("🔥 5 Helps")
    if completed_count >= 15:
        badges.append("🏆 Top Helper")
    if completed_count >= 30:
        badges.append("👑 Campus Legend")
    return badges


@app.route("/leaderboard")
@login_required
def leaderboard_page():
    rows = (db.session.query(BarterRequest.helper_id, db.func.count(BarterRequest.id))
            .filter_by(status="completed").group_by(BarterRequest.helper_id)
            .order_by(db.func.count(BarterRequest.id).desc()).limit(20).all())
    ranked = []
    for helper_id, count in rows:
        user = User.query.get(helper_id)
        if user:
            ranked.append({"name": user.name, "count": count, "credits": user.credits, "badges": badges_for(count)})
    return render_template("leaderboard.html", ranked=ranked)


# ============ MODULE 8: ASSIGNMENT SIMILARITY CHECKER (teacher) ============

@app.route("/assignment-checker")
@teacher_required
def assignment_checker_page():
    courses = [row[0] for row in db.session.query(AssignmentSubmission.course)
               .filter_by(teacher_id=session["user_id"]).distinct().all()]
    return render_template("assignment_checker.html", courses=courses)


@app.route("/api/assignment-checker", methods=["POST"])
@teacher_required
def upload_assignment():
    data = request.get_json()
    course = data.get("course", "").strip()
    student_name = data.get("student_name", "").strip()
    content = data.get("content", "").strip()
    if not course or not student_name or not content:
        return jsonify({"error": "course, student_name and content required"}), 400
    sub = AssignmentSubmission(teacher_id=session["user_id"], course=course,
                                student_name=student_name, content=content)
    db.session.add(sub)
    db.session.commit()
    return jsonify({"id": sub.id, "message": "Submission added"})


@app.route("/api/assignment-checker/check")
@teacher_required
def check_assignments():
    course = request.args.get("course", "").strip()
    subs = AssignmentSubmission.query.filter_by(teacher_id=session["user_id"], course=course).all()
    if len(subs) < 2:
        return jsonify({"pairs": [], "count": len(subs)})
    labeled = [(s.student_name, s.content) for s in subs]
    pairs = pairwise_similarity(labeled, min_score=0.35)
    return jsonify({"pairs": [{"a": a, "b": b, "score": s} for a, b, s in pairs], "count": len(subs)})


# ============ MODULE 9: COURSE RATINGS + SENTIMENT ============

@app.route("/course-ratings")
@login_required
def course_ratings_page():
    courses = [row[0] for row in db.session.query(CourseRating.course).distinct().all()]
    return render_template("course_ratings.html", courses=courses)


@app.route("/api/course-ratings", methods=["POST"])
@login_required
def submit_course_rating():
    data = request.get_json()
    course = data.get("course", "").strip()
    rating = int(data.get("rating", 0))
    review = data.get("review", "").strip()
    if not course or not (1 <= rating <= 5):
        return jsonify({"error": "course and a rating 1-5 required"}), 400
    sentiment = analyze_sentiment(review) if review else "neutral"
    db.session.add(CourseRating(user_id=session["user_id"], course=course, rating=rating,
                                 review=review, sentiment=sentiment))
    db.session.commit()
    return jsonify({"message": "Thanks for the feedback!", "sentiment": sentiment})


@app.route("/api/course-ratings/summary")
@login_required
def course_ratings_summary():
    course = request.args.get("course", "").strip()
    ratings = CourseRating.query.filter_by(course=course).all()
    if not ratings:
        return jsonify({"average": 0, "count": 0, "sentiment_breakdown": {}, "recent": []})
    avg = round(sum(r.rating for r in ratings) / len(ratings), 2)
    breakdown = {"positive": 0, "neutral": 0, "negative": 0}
    for r in ratings:
        breakdown[r.sentiment or "neutral"] += 1
    recent = [{"rating": r.rating, "review": r.review, "sentiment": r.sentiment}
              for r in sorted(ratings, key=lambda x: x.created_at, reverse=True)[:10]]
    return jsonify({"average": avg, "count": len(ratings), "sentiment_breakdown": breakdown, "recent": recent})


# ============ MODULE 10: AI MOCK TEST GENERATOR ============

@app.route("/mock-test")
@login_required
def mock_test_page():
    subjects = [row[0] for row in db.session.query(PYQDoc.subject).distinct().all()]
    return render_template("mock_test.html", subjects=subjects)


@app.route("/api/mock-test/generate", methods=["POST"])
@login_required
def generate_mock_test_route():
    data = request.get_json()
    subject = data.get("subject", "").strip()
    if not subject:
        return jsonify({"error": "subject required"}), 400

    pyq_docs = PYQDoc.query.filter_by(subject=subject).all()
    topics = extract_top_topics([d.raw_text for d in pyq_docs], top_n=12) if pyq_docs else []
    notes = NotePost.query.filter_by(subject=subject).order_by(NotePost.upvotes.desc()).limit(5).all()
    snippets = [n.content[:600] for n in notes]

    questions = generate_mock_test(subject, topics, snippets)
    mt = MockTest(user_id=session["user_id"], subject=subject, questions_json=json.dumps(questions))
    db.session.add(mt)
    db.session.commit()
    return jsonify({"id": mt.id, "questions": questions, "based_on_topics": len(topics), "based_on_notes": len(snippets)})


# ============ MODULE 11: AI STUDY GROUP AUTO-MATCHER ============

@app.route("/study-groups")
@login_required
def study_groups_page():
    my_groups = (db.session.query(StudyGroup).join(StudyGroupMember)
                 .filter(StudyGroupMember.user_id == session["user_id"]).all())
    return render_template("study_groups.html", my_groups=my_groups)


@app.route("/api/study-groups/find", methods=["POST"])
@login_required
def find_study_group():
    my_profile = SkillProfile.query.filter_by(user_id=session["user_id"]).first()
    if not my_profile or not my_profile.needs_help_with.strip():
        return jsonify({"error": "Fill in 'needs help with' on your Skill Barter profile first"}), 400

    others = (SkillProfile.query.filter(SkillProfile.user_id != session["user_id"])
              .filter(SkillProfile.needs_help_with != "").all())
    corpus = [p.needs_help_with for p in others]
    matches = rank_by_similarity(my_profile.needs_help_with, corpus, top_k=6, min_score=0.15)
    if not matches:
        return jsonify({"members": [], "message": "No one else is struggling with something similar right now — check back later."})

    group = StudyGroup(topic=my_profile.needs_help_with[:150])
    db.session.add(group)
    db.session.commit()
    db.session.add(StudyGroupMember(group_id=group.id, user_id=session["user_id"]))

    members = []
    for idx, score in matches:
        p = others[idx]
        db.session.add(StudyGroupMember(group_id=group.id, user_id=p.user_id))
        notify(p.user_id, f"You've been matched into a study group for: {group.topic[:60]}", "/study-groups")
        members.append({"name": p.user.name, "topic": p.needs_help_with, "match_score": round(score * 100, 1)})
    db.session.commit()

    return jsonify({"group_id": group.id, "topic": group.topic, "members": members})


# ============ MODULE 12: RESOURCE MARKETPLACE (books/gear rent-sell) ============

@app.route("/marketplace")
@login_required
def marketplace_page():
    items = MarketplaceItem.query.filter_by(sold=False).order_by(MarketplaceItem.created_at.desc()).all()
    return render_template("marketplace.html", items=items, user=current_user())


@app.route("/api/marketplace", methods=["POST"])
@login_required
def create_marketplace_item():
    data = request.get_json()
    title = data.get("title", "").strip()
    description = data.get("description", "").strip()
    price = int(data.get("price", 0) or 0)
    category = data.get("category", "other").strip()
    if not title:
        return jsonify({"error": "title required"}), 400
    item = MarketplaceItem(user_id=session["user_id"], title=title, description=description,
                            price=price, category=category)
    db.session.add(item)
    db.session.commit()

    # reuse the same matching engine to alert students whose "needs_help_with"/lost posts mention this item
    candidates = LostFoundPost.query.filter_by(kind="lost", resolved=False).all()
    corpus = [f"{c.title} {c.description}" for c in candidates]
    matches = rank_by_similarity(f"{title} {description}", corpus, top_k=3, min_score=0.2)
    for idx, score in matches:
        notify(candidates[idx].user_id, f"A marketplace listing might match what you're looking for: {title}", "/marketplace")

    return jsonify({"id": item.id, "title": item.title})


@app.route("/api/marketplace/<int:item_id>/sold", methods=["POST"])
@login_required
def mark_item_sold(item_id):
    item = MarketplaceItem.query.filter_by(id=item_id, user_id=session["user_id"]).first()
    if not item:
        return jsonify({"error": "Not found"}), 404
    item.sold = True
    db.session.commit()
    return jsonify({"message": "Marked as sold"})


# ============ MODULE 13: CAMPUS EVENTS + SMART REMINDERS ============

@app.route("/events")
@login_required
def events_page():
    events = CampusEvent.query.order_by(CampusEvent.event_date.asc()).all()
    my_rsvps = {r.event_id for r in EventRSVP.query.filter_by(user_id=session["user_id"]).all()}
    return render_template("events.html", events=events, my_rsvps=my_rsvps)


@app.route("/api/events", methods=["POST"])
@login_required
def create_event():
    data = request.get_json()
    title = data.get("title", "").strip()
    description = data.get("description", "").strip()
    event_date = data.get("event_date", "").strip()
    location = data.get("location", "").strip()
    if not title or not event_date:
        return jsonify({"error": "title and event_date required"}), 400
    event = CampusEvent(title=title, description=description, event_date=event_date,
                         location=location, created_by=session["user_id"])
    db.session.add(event)
    db.session.commit()
    return jsonify({"id": event.id, "title": event.title})


@app.route("/api/events/<int:event_id>/rsvp", methods=["POST"])
@login_required
def rsvp_event(event_id):
    event = CampusEvent.query.get_or_404(event_id)
    existing = EventRSVP.query.filter_by(event_id=event_id, user_id=session["user_id"]).first()
    if existing:
        return jsonify({"message": "Already RSVP'd"})
    db.session.add(EventRSVP(event_id=event_id, user_id=session["user_id"]))
    db.session.commit()
    notify(session["user_id"], f"Reminder set for {event.title} on {event.event_date}", "/events")
    return jsonify({"message": "RSVP'd — you'll see a reminder in your notifications"})


# ============ MODULE 14: CAREER / ELECTIVE RECOMMENDER ============

@app.route("/career")
@login_required
def career_page():
    return render_template("career.html")


@app.route("/api/career/recommend", methods=["POST"])
@login_required
def career_recommend():
    data = request.get_json()
    interests = data.get("interests", "").strip()
    profile = SkillProfile.query.filter_by(user_id=session["user_id"]).first()
    can_teach = profile.can_teach if profile else ""
    needs_help_with = profile.needs_help_with if profile else ""
    advice = recommend_career_paths(can_teach, needs_help_with, interests)
    return jsonify({"advice": advice})


# ============ MODULE 15: ANALYTICS DASHBOARD (admin/teacher impact metrics) ============

@app.route("/analytics")
@teacher_required
def analytics_page():
    stats = {
        "total_students": User.query.filter_by(role="student").count(),
        "total_teachers": User.query.filter_by(role="teacher").count(),
        "lost_found_posts": LostFoundPost.query.count(),
        "notes_shared": NotePost.query.count(),
        "doubts_asked": DoubtPost.query.count(),
        "barter_requests": BarterRequest.query.count(),
        "barter_completed": BarterRequest.query.filter_by(status="completed").count(),
        "pyq_docs": PYQDoc.query.count(),
        "pulse_submissions": PulseFeedback.query.count(),
        "course_ratings": CourseRating.query.count(),
        "mock_tests_generated": MockTest.query.count(),
        "study_groups": StudyGroup.query.count(),
        "marketplace_items": MarketplaceItem.query.count(),
        "campus_events": CampusEvent.query.count(),
        "assignments_checked": AssignmentSubmission.query.count(),
    }
    module_usage = sorted(
        [
            ("Lost & Found", stats["lost_found_posts"]),
            ("Notes", stats["notes_shared"]),
            ("Doubt Solver", stats["doubts_asked"]),
            ("Skill Barter", stats["barter_requests"]),
            ("PYQ Predictor", stats["pyq_docs"]),
            ("Anonymous Pulse", stats["pulse_submissions"]),
            ("Course Ratings", stats["course_ratings"]),
            ("Mock Tests", stats["mock_tests_generated"]),
            ("Study Groups", stats["study_groups"]),
            ("Marketplace", stats["marketplace_items"]),
            ("Events", stats["campus_events"]),
        ], key=lambda x: x[1], reverse=True
    )
    return render_template("analytics.html", stats=stats, module_usage=module_usage)


with app.app_context():
    db.create_all()

if __name__ == "__main__":
    app.run(debug=True, port=5000)
