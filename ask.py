"""Ask questions about your saved reels ("a recipe with chicken and tomatoes", "a sports anime").

Retrieval-augmented: every saved recipe, place, watchlist title, note and event becomes a short text
document, embedded locally (fastembed, multilingual MiniLM on CPU) and cached in the `embeddings` table.
A question is matched by meaning plus exact words, and the closest documents go to the Groq chat model,
which answers only from them and says which ones it used.

  python slopsort.py ask "suggest a sports anime"
"""
import hashlib
import json
import os
import re
import sys

import numpy as np

import db

EMBED_MODEL = os.getenv("EMBED_MODEL", "sentence-transformers/paraphrase-multilingual-MiniLM-L12-v2")
TOP_K = 10
HISTORY_TURNS = 6

# Words that say which list the question is about; matching documents get a small boost.
INTENT = {
    "recipe": r"recipe|cook|dish|bake|ingredient|khana|banana|banaun|dinner|lunch|breakfast|snack",
    "watch": r"anime|movie|film|show|series|watch|binge|documentar|dekh",
    "place": r"place|cafe|caf[eé]|restaurant|visit|trip|travel|eat|food|ghum|ghoom|jagah|stay",
    "event": r"event|concert|festival|gig|release|ticket",
    "note": r"tool|tip|app|website|note|learn|ai\b|how to|kaise",
}
BOOST = 0.12

_model = None


def model():
    global _model
    if _model is None:
        from fastembed import TextEmbedding
        _model = TextEmbedding(EMBED_MODEL)
    return _model


def embed(texts):
    return np.array(list(model().embed(texts)), dtype=np.float32)


def joined(*parts, sep=". "):
    return sep.join(p for p in (str(x).strip() for x in parts if x) if p)


def documents(conn):
    """One short text per saved thing, with what the UI needs to show it."""
    docs = []
    for r in conn.execute(
            """SELECT p.*, r.url, json_extract(i.fields, '$.title') AS reel_title FROM places p
               JOIN reels r ON r.id = p.reel_id LEFT JOIN items i ON i.reel_id = p.reel_id"""):
        where = ", ".join(x for x in (r["city"], r["region"], r["country"]) if x)
        docs.append({"id": f"place:{r['id']}", "kind": "place", "title": r["name"], "subtitle": where,
                     "url": r["url"], "tab": f"/?area={r['city'] or r['region'] or r['country'] or ''}#map",
                     "text": joined(f"Place: {r['name']}", r["category"], f"In {where}" if where else None,
                                    r["note"], f"Price: {r['price']}" if r["price"] else None,
                                    f"From: {r['reel_title']}" if r["reel_title"] else None)})
    for r in conn.execute("SELECT rc.*, r.url FROM recipes rc JOIN reels r ON r.id = rc.reel_id"):
        ingredients = json.loads(r["ingredients"] or "[]")
        steps = " ".join(json.loads(r["steps"] or "[]"))
        docs.append({"id": f"recipe:{r['id']}", "kind": "recipe", "title": r["title"] or "Untitled recipe",
                     "subtitle": f"{len(ingredients)} ingredients", "url": r["url"], "tab": "#recipes",
                     "text": joined(f"Recipe: {r['title']}", "Ingredients: " + ", ".join(ingredients),
                                    f"Takes {r['time_minutes']} minutes" if r["time_minutes"] else None,
                                    f"Steps: {steps[:700]}" if steps else None)})
    for r in conn.execute("SELECT w.*, r.url FROM watchlist w JOIN reels r ON r.id = w.reel_id"):
        genres = json.loads(r["genres"] or "[]")
        docs.append({"id": f"watch:{r['id']}", "kind": "watch", "title": r["title"],
                     "subtitle": joined(r["kind"], r["year"], sep=", "), "url": r["url"], "tab": "#watch",
                     "text": joined(f"To watch ({r['kind'] or 'title'}): {r['title']}",
                                    f"Year {r['year']}" if r["year"] else None,
                                    "Genres: " + ", ".join(genres) if genres else None, r["description"],
                                    "Already watched" if r["watched"] else "Not watched yet")})
    for r in conn.execute("SELECT n.*, r.url FROM notes n JOIN reels r ON r.id = n.reel_id"):
        points = json.loads(r["points"] or "[]")
        resources = json.loads(r["resources"] or "[]")
        docs.append({"id": f"note:{r['id']}", "kind": "note", "title": r["title"], "subtitle": r["topic"] or "",
                     "url": r["url"], "tab": "#notes",
                     "text": joined(f"Note ({r['topic'] or 'info'}): {r['title']}", " ".join(points),
                                    "Mentions: " + ", ".join(
                                        joined(x["name"], x.get("note"), sep=": ") for x in resources)
                                    if resources else None)})
    for r in conn.execute("SELECT e.*, r.url FROM events e JOIN reels r ON r.id = e.reel_id"):
        docs.append({"id": f"event:{r['id']}", "kind": "event", "title": r["title"],
                     "subtitle": joined(r["event_date"], r["venue"], sep=", "), "url": r["url"], "tab": "#events",
                     "text": joined(f"Event: {r['title']}", f"On {r['event_date']}" if r["event_date"] else None,
                                    r["event_time"], f"At {r['venue']}" if r["venue"] else None,
                                    f"Tickets on sale {r['ticket_sale_date']}" if r["ticket_sale_date"] else None)})
    return docs


def index(conn, docs):
    """Vectors for every document: embed only new or changed ones, drop ones that are gone."""
    stored = {r["doc_id"]: (r["hash"], r["vector"]) for r in conn.execute("SELECT * FROM embeddings")}
    hashes = {d["id"]: hashlib.sha1(d["text"].encode()).hexdigest() for d in docs}
    todo = [d for d in docs if stored.get(d["id"], (None,))[0] != hashes[d["id"]]]
    with conn:
        if todo:
            for d, vec in zip(todo, embed([d["text"] for d in todo])):
                conn.execute("INSERT OR REPLACE INTO embeddings (doc_id, hash, vector) VALUES (?, ?, ?)",
                             (d["id"], hashes[d["id"]], vec.tobytes()))
                stored[d["id"]] = (hashes[d["id"]], vec.tobytes())
        gone = set(stored) - set(hashes)
        conn.executemany("DELETE FROM embeddings WHERE doc_id = ?", [(g,) for g in gone])
    return np.stack([np.frombuffer(stored[d["id"]][1], dtype=np.float32) for d in docs]) if docs else None


def words(text):
    return {w for w in re.findall(r"[a-z0-9ऀ-ॿ]+", text.lower()) if len(w) >= 3}


def search(conn, query, k=TOP_K):
    docs = documents(conn)
    if not docs:
        return []
    vectors = index(conn, docs)
    q = embed([query])[0]
    scores = vectors @ q / (np.linalg.norm(vectors, axis=1) * np.linalg.norm(q) + 1e-9)
    lowered = query.lower()
    for kind, pattern in INTENT.items():
        if re.search(pattern, lowered):
            scores += BOOST * np.array([d["kind"] == kind for d in docs])
    # exact words (names, ingredients) count too: "Ponytail", "tomato"
    qwords = words(query)
    hits = np.array([len(qwords & words(d["text"] + " " + d["title"])) for d in docs], dtype=np.float32)
    scores += 0.08 * hits
    order = np.argsort(-scores)[:k]
    return [dict(docs[i], score=float(scores[i])) for i in order]


SYSTEM = """You answer questions about the user's own saved Instagram reels: recipes, places to visit,
a watchlist, notes (tips, tools, facts) and events. You are given the saved items that best match the
question, numbered.

- Answer only from these saved items. Recommend from them and say in a few words why each fits
  (which ingredients match, what the anime is about, where the cafe is).
- If nothing fits exactly, say so, then offer saved items of the same kind that partly fit (a chicken
  recipe without tomatoes for "chicken and tomatoes"). Do not offer a different kind of thing (no anime
  for a horror-movie question); if nothing is close, just say nothing saved matches. Never invent
  items, ingredients, places or details that are not in the saved items.
- Answer in the language of the question, in the same script: a question written in Latin letters gets
  an answer in Latin letters only (English, or Hinglish like "haan, ye recipe 30 min mein ban jayegi"),
  even if it is in Hindi. Use Devanagari only if the question was written in Devanagari.
- Small inferences from the saved details are fine if you say so (e.g. estimate cooking time from the
  steps: "about 40 minutes, judging by the steps").
  Keep it short: one or two sentences, or a short list with "- " at the start of each line. No markdown
  headings or bold.
- Refer to items by name, not by their number.
Answer JSON: {"answer": "...", "items": [numbers of the saved items you recommended or relied on]}"""

ANSWER_SCHEMA = {
    "type": "object",
    "properties": {"answer": {"type": "string"}, "items": {"type": "array", "items": {"type": "integer"}}},
    "required": ["answer", "items"],
}


def ask(conn, question, history=()):
    """history: earlier turns as [{"role": "user"|"assistant", "content": str}]. Returns answer + items used."""
    from classify import GROQ_MODEL, groq_json
    history = [h for h in history if h.get("role") in ("user", "assistant") and h.get("content")][-HISTORY_TURNS:]
    # a follow-up ("any vegetarian one?") is searched together with the question before it
    previous = next((h["content"] for h in reversed(history) if h["role"] == "user"), "")
    found = search(conn, f"{previous} {question}".strip() if len(question.split()) < 6 else question)
    context = "\n".join(f"[{i}] {d['text']}" for i, d in enumerate(found, 1)) or "(nothing saved yet)"
    messages = [{"role": "system", "content": SYSTEM}, *history,
                {"role": "user", "content": f"Saved items:\n{context}\n\nQuestion: {question}"}]
    result = groq_json(GROQ_MODEL, messages, schema=ANSWER_SCHEMA, max_tokens=1200, temperature=0.2)
    used = [found[n - 1] for n in dict.fromkeys(result.get("items") or []) if isinstance(n, int) and 0 < n <= len(found)]
    keep = ("id", "kind", "title", "subtitle", "url", "tab")
    answer = re.sub(r"\s*(\((item|items)\s[\d, and]+\)|\[\d+(,\s*\d+)*\])", "", result.get("answer") or "")
    return {"answer": answer.strip(), "items": [{k: d[k] for k in keep} for d in used]}


if __name__ == "__main__":
    if len(sys.argv) < 2:
        sys.exit('Usage: python ask.py "your question"')
    print(json.dumps(ask(db.connect(), " ".join(sys.argv[1:])), indent=2, ensure_ascii=False))
