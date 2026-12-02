"""Knowledge-base retrieval for drafting.

Articles are Markdown files in kb/ (first "# " line is the title; optional
"categories: a, b" line boosts matches for those ticket categories). Ranking is BM25,
which needs no extra infrastructure. Swap in pgvector embeddings when the KB grows
beyond a few hundred articles.
"""

import math
import re
from collections import Counter
from dataclasses import dataclass
from functools import lru_cache

from app.config import KB_DIR

_TOKEN = re.compile(r"[a-z0-9]+")
_STOP = set(
    "a an and are as at be but by for from has have i if in is it its my of on or our so that the this to was we "
    "with you your me can not do does did will would could should please hi hello thanks thank".split()
)


def _tokens(text: str) -> list[str]:
    return [t for t in _TOKEN.findall(text.lower()) if t not in _STOP and len(t) > 1]


@dataclass
class Article:
    id: str
    title: str
    text: str
    categories: list[str]
    tokens: Counter
    length: int


@lru_cache
def _index() -> tuple[list[Article], dict[str, int], float]:
    articles: list[Article] = []
    for path in sorted(KB_DIR.glob("*.md")):
        raw = path.read_text(encoding="utf-8")
        title = next((l[2:].strip() for l in raw.splitlines() if l.startswith("# ")), path.stem)
        cats_line = re.search(r"^categories:\s*(.+)$", raw, re.M | re.I)
        cats = [c.strip() for c in cats_line.group(1).split(",")] if cats_line else []
        text = re.sub(r"^categories:.*$", "", raw, flags=re.M | re.I).strip()
        toks = _tokens(title + " " + title + " " + text)
        articles.append(Article(path.stem, title, text, cats, Counter(toks), len(toks)))
    df: dict[str, int] = Counter()
    for a in articles:
        df.update(set(a.tokens))
    avg = sum(a.length for a in articles) / len(articles) if articles else 1.0
    return articles, dict(df), avg


def search(query: str, category: str | None = None, k: int = 3) -> list[dict]:
    articles, df, avg = _index()
    if not articles:
        return []
    q = _tokens(query)
    n = len(articles)
    k1, b = 1.5, 0.75
    scored = []
    for a in articles:
        score = 0.0
        for t in set(q):
            f = a.tokens.get(t, 0)
            if not f:
                continue
            idf = math.log(1 + (n - df[t] + 0.5) / (df[t] + 0.5))
            score += idf * f * (k1 + 1) / (f + k1 * (1 - b + b * a.length / avg))
        if category and category in a.categories:
            score *= 1.5
        if score > 0:
            scored.append((score, a))
    scored.sort(key=lambda x: x[0], reverse=True)
    return [{"id": a.id, "title": a.title, "text": a.text, "score": round(s, 2)} for s, a in scored[:k] if s >= 1.0]
