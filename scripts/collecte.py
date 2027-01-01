#!/usr/bin/env python3
"""Collecte les actualités IA / cybersécurité, les résume en français
et écrit docs/news.json. Bibliothèques standards uniquement."""

import hashlib
import html
import json
import os
import re
import sys
import time
import urllib.error
import urllib.request
import xml.etree.ElementTree as ET
from datetime import datetime, timezone

# Sources à vérifier : les adresses des flux peuvent changer.
FEEDS = {
    "Korben": "https://korben.info/feed",
    "Numerama": "https://www.numerama.com/feed/",
    "BleepingComputer": "https://www.bleepingcomputer.com/feed/",
    "The Hacker News": "https://feeds.feedburner.com/TheHackersNews",
    "MIT Technology Review": "https://www.technologyreview.com/feed/",
}

KEYWORDS = [
    "ia", "intelligence artificielle", "ai", "llm", "openai", "anthropic",
    "mistral", "gemini", "hacking", "hacker", "cyber", "sécurité", "securite",
    "faille", "vulnérabilité", "vulnerability", "malware", "ransomware",
    "breach", "phishing", "cve",
]
KEYWORD_RE = re.compile(r"\b(" + "|".join(map(re.escape, KEYWORDS)) + r")\b", re.IGNORECASE)

# Ordre de priorité des fournisseurs. Si l'un est épuisé, on passe au suivant.
PROVIDERS = [
    {"name": "Groq", "url": "https://api.groq.com/openai/v1/chat/completions",
     "key_env": "GROQ_API_KEY", "model": "openai/gpt-oss-120b"},
    {"name": "Mistral", "url": "https://api.mistral.ai/v1/chat/completions",
     "key_env": "MISTRAL_API_KEY", "model": "mistral-small-latest"},
]

PROMPT = (
    "Tu es rédacteur d'une revue de veille en cybersécurité et en IA. "
    "Résume l'article suivant en français, en 2 ou 3 phrases claires, "
    "sans introduction ni commentaire. Réponds uniquement avec le résumé.\n\n"
    "Titre : {title}\n\nTexte : {summary}"
)

MAX_NEW_PER_RUN = 25
MAX_STORED = 200
DATA_FILE = os.path.join("docs", "news.json")
SEEN_FILE = os.path.join("data", "seen.json")
USER_AGENT = "revue-ia-cyber/1.0"


def fetch(url):
    req = urllib.request.Request(url, headers={"User-Agent": USER_AGENT})
    with urllib.request.urlopen(req, timeout=20) as r:
        return r.read()


def clean(text):
    text = re.sub(r"<[^>]+>", " ", text or "")
    return re.sub(r"\s+", " ", html.unescape(text)).strip()


def local(tag):
    return tag.rsplit("}", 1)[-1]


def child_text(el, name):
    for c in el:
        if local(c.tag) == name:
            return (c.text or "").strip()
    return ""


def child_link(el):
    for c in el:
        if local(c.tag) == "link":
            if c.get("href"):          # format Atom
                return c.get("href")
            if c.text:                 # format RSS
                return c.text.strip()
    return ""


def parse_feed(data, source):
    root = ET.fromstring(data)
    items = []
    for el in root.iter():
        if local(el.tag) not in ("item", "entry"):
            continue
        title = clean(child_text(el, "title"))
        link = child_link(el)
        summary = clean(child_text(el, "description")
                        or child_text(el, "summary")
                        or child_text(el, "content"))
        if title and link:
            items.append({"title": title, "link": link,
                          "summary": summary[:1500], "source": source})
    return items


def is_relevant(item):
    return bool(KEYWORD_RE.search(item["title"] + " " + item["summary"]))


def ask(provider, prompt):
    body = json.dumps({
        "model": provider["model"],
        "messages": [{"role": "user", "content": prompt}],
        "temperature": 0.3,
    }).encode("utf-8")
    req = urllib.request.Request(provider["url"], data=body, headers={
        "Content-Type": "application/json",
        "Authorization": "Bearer " + provider["key"],
        "User-Agent": USER_AGENT,
    })
    with urllib.request.urlopen(req, timeout=60) as r:
        out = json.loads(r.read())
    return out["choices"][0]["message"]["content"].strip()


def summarize(item, providers):
    prompt = PROMPT.format(title=item["title"],
                           summary=item["summary"] or item["title"])
    for p in list(providers):
        try:
            return ask(p, prompt), p["name"]
        except urllib.error.HTTPError as e:
            print(f"  {p['name']} : erreur HTTP {e.code}", file=sys.stderr)
            if e.code == 429:          # quota atteint : on retire ce fournisseur
                providers.remove(p)
        except Exception as e:
            print(f"  {p['name']} : {e}", file=sys.stderr)
    return None, None


def load_json(path, default):
    if os.path.exists(path):
        with open(path, encoding="utf-8") as f:
            return json.load(f)
    return default


def save_json(path, data):
    os.makedirs(os.path.dirname(path), exist_ok=True)
    with open(path, "w", encoding="utf-8") as f:
        json.dump(data, f, ensure_ascii=False, indent=2)


def main():
    now = datetime.now(timezone.utc).isoformat(timespec="minutes")

    providers = []
    for p in PROVIDERS:
        key = os.environ.get(p["key_env"], "").strip()
        if key:
            providers.append({**p, "key": key})
    if not providers:
        print("Aucune clé API trouvée : les articles seront publiés sans résumé.",
              file=sys.stderr)

    seen = load_json(SEEN_FILE, {})
    news = load_json(DATA_FILE, {"articles": []})["articles"]

    candidates = []
    for source, url in FEEDS.items():
        try:
            items = parse_feed(fetch(url), source)
        except Exception as e:
            print(f"{source} : flux inaccessible ({e})", file=sys.stderr)
            continue
        for it in items:
            it["id"] = hashlib.sha1(it["link"].encode("utf-8")).hexdigest()[:16]
            if it["id"] not in seen and is_relevant(it):
                candidates.append(it)

    new_articles = []
    for it in candidates[:MAX_NEW_PER_RUN]:
        if providers:
            summary, by = summarize(it, providers)
            time.sleep(2)              # on respecte les limites de requêtes
        else:
            summary, by = None, None
        it["summary_fr"] = summary or ""
        it["summarized_by"] = by
        it["fetched_at"] = now
        seen[it["id"]] = now
        new_articles.append(it)

    news = (new_articles + news)[:MAX_STORED]
    seen = dict(sorted(seen.items(), key=lambda kv: kv[1], reverse=True)[:5000])

    save_json(DATA_FILE, {"updated": now, "articles": news})
    save_json(SEEN_FILE, seen)
    print(f"{len(new_articles)} nouveaux articles ajoutés.")


if __name__ == "__main__":
    main()
