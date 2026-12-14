#!/usr/bin/env python3
"""
BagelUp newsletter -> two-host AI podcast.

Each run:
  1. Checks Fastmail (IMAP) for new emails from the newsletter sender.
  2. Strips ads, promos and footers, and picks out the news stories.
  3. Opens each linked article and pulls the full text.
  4. Has Gemini write a two-host conversation covering every story.
  5. Turns the script into audio with two Gemini voices (free tier).
  6. Publishes the MP3 and an updated private podcast feed (docs/feed.xml).

Local testing:
  python podcast.py --eml sample.eml --parse-only   # show what it extracts, no network
  python podcast.py --eml sample.eml                 # full run on one saved email
"""
import argparse
import base64
import datetime as dt
import email
import email.utils
import html
import imaplib
import json
import os
import re
import subprocess
import sys
import tempfile
import time
import wave
from email import policy
from pathlib import Path
from urllib.parse import urlparse

import requests
from bs4 import BeautifulSoup

ROOT = Path(__file__).resolve().parent
DOCS = ROOT / "docs"
EPISODES = DOCS / "episodes"
STATE_FILE = ROOT / "state.json"


def env(name, default):
    value = os.getenv(name, "").strip()
    return value if value else default


CFG = {
    "sender": env("NEWSLETTER_SENDER", "sam@bagelup.com"),
    "folders": [f.strip() for f in env("IMAP_FOLDERS", "INBOX,Archive").split(",") if f.strip()],
    "imap_host": env("IMAP_HOST", "imap.fastmail.com"),
    "show_title": env("SHOW_TITLE", "BagelUp Briefing"),
    "show_description": env("SHOW_DESCRIPTION", "A private, AI-hosted podcast made from the BagelUp newsletter and the articles it links to."),
    "listener_note": env("LISTENER_NOTE", "The listener runs a small-batch wholesale bagel business and listens for industry news, trends and ideas."),
    "host_a": env("HOST_A_NAME", "Ben"),
    "host_b": env("HOST_B_NAME", "Maya"),
    "voice_a": env("HOST_A_VOICE", "Puck"),
    "voice_b": env("HOST_B_VOICE", "Aoede"),
    "voice_style": env("VOICE_STYLE", "a relaxed, friendly podcast conversation at a natural pace"),
    "host_a_style": env("HOST_A_STYLE", "a grown man in his early 40s: mature, grounded and self-assured, with a warm, steady, slightly lower voice. Same natural pace and friendly energy, not slow and not deep or booming"),
    "host_b_style": env("HOST_B_STYLE", "her natural voice"),
    "text_models": [m.strip() for m in env("TEXT_MODEL", "gemini-3.8-flash,gemini-3.6-flash,gemini-3.5-flash-lite").split(",")],
    "pick_models": [m.strip() for m in env("PICK_MODEL", "gemini-3.5-flash-lite,gemini-3.8-flash").split(",")],
    "tts_models": [m.strip() for m in env("TTS_MODEL", "gemini-3.8-flash-tts,gemini-2.5-flash-preview-tts").split(",")],
    "max_new": int(env("MAX_NEW_EMAILS", "4")),
    "lookback_days": int(env("LOOKBACK_DAYS", "3650")),
    "keep_episodes": int(env("KEEP_EPISODES", "30")),
    "max_article_chars": int(env("MAX_ARTICLE_CHARS", "12000")),
}

API = "https://generativelanguage.googleapis.com/v1beta"
UA = ("Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) AppleWebKit/537.36 "
      "(KHTML, like Gecko) Chrome/131.0 Safari/537.36")

# Links that must never be followed (following some of these can unsubscribe you).
NEVER_FOLLOW = re.compile(
    r"unsubscribe|/manage/preferences|update.?profile|forward-to-friend|/vcard|"
    r"mailchimp\.com|mailchimpsites\.com/manage|/abuse|optout|opt-out", re.I)
NEVER_FOLLOW_TEXT = re.compile(r"unsubscribe|preferences|forward to a friend|address book|view (this email )?in (your )?browser", re.I)
# Destinations with no readable article text.
NO_TEXT_DOMAINS = ("youtube.com", "youtu.be", "instagram.com", "facebook.com", "tiktok.com",
                   "x.com", "twitter.com", "podcasts.apple.com", "spotify.com", "linkedin.com",
                   "threads.net", "vimeo.com")


def log(*a):
    print(*a, flush=True)


# ----------------------------------------------------------------------------- state

def load_state():
    if STATE_FILE.exists():
        return json.loads(STATE_FILE.read_text())
    return {"processed": [], "failures": {}, "episodes": []}


def save_state(state):
    state["processed"] = state["processed"][-500:]
    STATE_FILE.write_text(json.dumps(state, indent=2))


# ----------------------------------------------------------------------------- email

def fetch_new_emails(state):
    user = os.environ["FASTMAIL_USER"].strip()
    password = re.sub(r"\s+", "", os.environ["FASTMAIL_APP_PASSWORD"])  # app passwords never contain spaces
    since = (dt.date.today() - dt.timedelta(days=CFG["lookback_days"])).strftime("%d-%b-%Y")
    found = {}
    M = imaplib.IMAP4_SSL(CFG["imap_host"], 993)
    try:
        M.login(user, password)
    except imaplib.IMAP4.error as e:
        raise SystemExit(
            f"Fastmail rejected the login ({e}). Check that the FASTMAIL_USER secret is the address you "
            f"sign in to Fastmail with, and that FASTMAIL_APP_PASSWORD is the app password with IMAP access.")
    try:
        for folder in CFG["folders"]:
            typ, _ = M.select(f'"{folder}"', readonly=True)
            if typ != "OK":
                log(f"  (folder {folder!r} not found, skipping)")
                continue
            typ, data = M.search(None, "FROM", f'"{CFG["sender"]}"', "SINCE", since)
            if typ != "OK":
                continue
            for num in data[0].split():
                typ, msg_data = M.fetch(num, "(BODY.PEEK[])")  # PEEK = don't mark as read
                if typ != "OK" or not msg_data or not isinstance(msg_data[0], tuple):
                    continue
                msg = email.message_from_bytes(msg_data[0][1], policy=policy.default)
                mid = (msg.get("Message-ID") or "").strip()
                if mid and mid not in state["processed"] and mid not in found:
                    found[mid] = msg
    finally:
        try:
            M.logout()
        except Exception:
            pass

    msgs = sorted(found.values(), key=msg_date)
    limit = 1 if not state["processed"] else CFG["max_new"]  # first run: newest email only
    return msgs[-limit:]


def msg_date(msg):
    try:
        return email.utils.parsedate_to_datetime(msg["Date"])
    except Exception:
        return dt.datetime.now(dt.timezone.utc)


def parse_newsletter(msg):
    """Return the newsletter's readable text plus a numbered list of its links with context."""
    part = msg.get_body(("html",))
    if part is None:
        plain = msg.get_body(("plain",))
        body = plain.get_content() if plain else ""
        body_html = "<pre>" + html.escape(body) + "</pre>"
    else:
        body_html = part.get_content()

    soup = BeautifulSoup(body_html, "html.parser")
    for tag in soup(["style", "script", "head", "title"]):
        tag.decompose()

    # Tag every link with a marker so the model can see exactly where each link sits in the text.
    candidates = []
    for n, a in enumerate(soup.find_all("a", href=True)):
        url = html.unescape(a["href"].strip())
        anchor = a.get_text(" ", strip=True)
        if not anchor:
            img = a.find("img")
            anchor = f"[image: {img.get('alt', '').strip()}]" if img else "[no text]"
        candidates.append((n, url, anchor))
        a.insert(0, f" ⟦{n}⟧ ")

    links, keep, seen_urls = [], {}, set()
    for n, url, anchor in candidates:
        if not url.startswith("http") or NEVER_FOLLOW.search(url) or NEVER_FOLLOW_TEXT.search(anchor):
            continue
        if url in seen_urls:
            continue
        seen_urls.add(url)
        keep[n] = len(links) + 1
        links.append({"id": keep[n], "url": url, "anchor": anchor[:120]})

    text = clean_text(soup.get_text("\n", strip=True))
    flat = re.sub(r"\s+", " ", text)
    for l in links:
        n = next(k for k, v in keep.items() if v == l["id"])
        i = flat.find(f"⟦{n}⟧")
        l["context"] = MARK.sub("", flat[max(0, i - 220):i + 120]).strip() if i >= 0 else ""

    text = MARK.sub(lambda m: f"[link {keep[int(m.group(1))]}]" if int(m.group(1)) in keep else "", text)
    text = re.sub(r"[ \t]+", " ", text)
    text = re.sub(r"\n{2,}", "\n", text)
    return text[:25000], links


MARK = re.compile(r"\s*⟦(\d+)⟧\s*")


def clean_text(s):
    # Remove invisible "preheader" padding characters that newsletters use.
    s = re.sub(r"[͏​‌‍⁠﻿­  ]+", " ", s)
    return s


# ----------------------------------------------------------------------------- Gemini

def api_key():
    return os.environ["GEMINI_API_KEY"]


class QuotaExhausted(RuntimeError):
    """The free tier's daily limit is used up. Try again tomorrow."""


def post_json(url, body, tries=6):
    delay = 15
    for attempt in range(1, tries + 1):
        try:
            r = requests.post(url, json=body, headers={"x-goog-api-key": api_key()}, timeout=300)
        except requests.RequestException as e:
            err = str(e)
        else:
            if r.status_code == 200:
                return r.json()
            err = f"HTTP {r.status_code}: {r.text[:400]}"
            if r.status_code in (400, 401, 403, 404):
                raise RuntimeError(err)  # not worth retrying
            if r.status_code == 429 and re.search(r"per ?day|PerDay|daily|exceeded your current quota", r.text, re.I):
                raise QuotaExhausted(err)
            m = re.search(r'"retryDelay":\s*"(\d+)', r.text)
            if m:
                delay = max(delay, int(m.group(1)) + 2)
        log(f"    retry {attempt}/{tries} in {delay}s ({err[:160]})")
        time.sleep(delay)
        delay = min(delay * 2, 120)
    raise RuntimeError(err)


def parse_json_text(text):
    text = text.strip()
    text = re.sub(r"^```(?:json)?\s*|\s*```$", "", text)
    try:
        return json.loads(text)
    except json.JSONDecodeError:
        m = re.search(r"\{.*\}", text, re.S)
        if m:
            return json.loads(m.group(0))
        raise


def gemini_json(system, prompt, models=None):
    last, busy = None, 0
    for model in (models or CFG["text_models"]):
        body = {
            "systemInstruction": {"parts": [{"text": system}]},
            "contents": [{"role": "user", "parts": [{"text": prompt}]}],
            "generationConfig": {"responseMimeType": "application/json"},
        }
        try:
            data = post_json(f"{API}/models/{model}:generateContent", body)
            parts = data["candidates"][0]["content"]["parts"]
            text = "".join(p.get("text", "") for p in parts if not p.get("thought"))
            return parse_json_text(text)
        except Exception as e:
            last = e
            if isinstance(e, QuotaExhausted) or re.search(r"HTTP (429|503)", str(e)):
                busy += 1
            log(f"    text model {model} failed: {str(e)[:200]}")
    if busy:
        raise QuotaExhausted(f"Gemini is at its free limit or overloaded right now: {str(last)[:150]}")
    raise RuntimeError(f"All text models failed: {last}")


# ----------------------------------------------------------------------------- stories

PICK_SYSTEM = """You read a newsletter email and separate the news content from everything else.
Return JSON only."""

PICK_PROMPT = """Below is the text of a newsletter email (each "[link N]" marks where link N appears), then a numbered list of every link with its link text and the words just before it.

Find the NEWS STORIES: articles, press coverage, features, industry news and shop openings or closings that the newsletter is reporting on.

Leave out completely: ads, sponsors, partner promotions, ticket offers, webinars, event registration, the newsletter's own products or services, job postings, social media buttons, "forward to a friend", and footer links.

Mark each story "main" (a top story or feature) or "brief" (a short item such as a shop opening or closing in a round-up list).

Group links that point to the same story (a story often has an image link, a headline link and a source-name link). Put the most likely article link first.

Return JSON in exactly this shape:
{{
  "has_news": true,
  "episode_title": "short, catchy episode title based on the main stories",
  "stories": [
    {{"headline": "...", "outlet": "publication name if known", "newsletter_summary": "what the newsletter says about it, in one or two sentences", "link_ids": [3, 4], "weight": "main"}}
  ],
  "quick_hits": "plain-text list of any other small news items that have no link, or an empty string"
}}
If the email has no news at all (for example it is only a promotion), return {{"has_news": false, "episode_title": "", "stories": [], "quick_hits": ""}}.

SUBJECT: {subject}

NEWSLETTER TEXT:
{text}

LINKS:
{links}
"""


def pick_stories(subject, text, links):
    link_lines = "\n".join(f'[{l["id"]}] text="{l["anchor"]}" | context="{l["context"]}"' for l in links)
    return gemini_json(PICK_SYSTEM, PICK_PROMPT.format(subject=subject, text=text, links=link_lines),
                       models=CFG["pick_models"])


def mailchimp_target(page):
    """Mailchimp sometimes shows a page instead of redirecting. Find the real destination in it."""
    for pat in (r'http-equiv=["\']?refresh["\']?[^>]*url=([^"\'>\s]+)',
                r'(?:window\.)?location(?:\.href)?\s*=\s*["\']([^"\']+)',
                r'href=["\'](https?://(?![^"\']*list-manage\.com)[^"\']+)'):
        m = re.search(pat, page or "", re.I)
        if m:
            target = html.unescape(m.group(1))
            if target.startswith("http") and not NEVER_FOLLOW.search(target):
                return target
    return None


def fetch_article(urls):
    import trafilatura

    best = {"url": urls[0] if urls else "", "text": "", "note": "could not open the article"}
    for url in urls:
        try:
            r = requests.get(url, headers={"User-Agent": UA, "Accept-Language": "en-US,en;q=0.9"},
                             timeout=45, allow_redirects=True)
        except requests.RequestException as e:
            log(f"      fetch failed: {e}")
            continue
        final = r.url
        if "list-manage.com" in urlparse(final).netloc:
            target = mailchimp_target(r.text)
            if not target:
                time.sleep(3)
                try:
                    r = requests.get(url, headers={"User-Agent": UA}, timeout=45, allow_redirects=True)
                    final = r.url
                    target = mailchimp_target(r.text) if "list-manage.com" in urlparse(final).netloc else None
                except requests.RequestException:
                    target = None
            if target:
                try:
                    r = requests.get(target, headers={"User-Agent": UA, "Accept-Language": "en-US,en;q=0.9"},
                                     timeout=45, allow_redirects=True)
                    final = r.url
                except requests.RequestException as e:
                    log(f"      fetch failed: {e}")
                    continue
        if NEVER_FOLLOW.search(final):
            continue
        domain = urlparse(final).netloc.lower()
        if any(domain == d or domain.endswith("." + d) for d in NO_TEXT_DOMAINS):
            if not best["text"]:
                best = {"url": final, "text": "", "note": "video or social media link, no article text"}
            continue
        text = trafilatura.extract(r.text, url=final, include_comments=False, include_tables=False,
                                   favor_recall=True) or ""
        text = text.strip()
        if len(text) > len(best["text"]):
            best = {"url": final, "text": text[:CFG["max_article_chars"]], "note": ""}
        if len(text) >= 600:
            break
    if best["text"] and len(best["text"]) < 600:
        best["note"] = "only a short preview was readable (likely a paywall)"
    return best


# ----------------------------------------------------------------------------- script

SCRIPT_SYSTEM = """You write scripts for a two-host conversational podcast. The hosts are {a} and {b}.
They are warm, curious and natural, like two longtime coworkers who know the food business, digging into the week's news.
Tone: easygoing and conversational. {a} is wry and deadpan, with the occasional dry one-liner.
{b} is upbeat and quick to laugh, and teases {a} back now and then.
They tell stories rather than read headlines, and they never sound like news anchors.

The news comes first. Banter is seasoning, not the meal:
- About one quick light moment per story (a line or two): a pun that grows out of the story, a funny reaction
  to a surprising detail, a bit of friendly teasing, or a playful take on a bagel debate. A callback to an
  earlier joke is welcome once or twice an episode.
- Then get straight back to the facts. Never let a joke run on or crowd out the details of the story.
- Humor never changes or invents facts about the news.

Rules:
- Go deep. Use the full article text for real detail: who, where, what happened, the backstory, numbers,
  notable things people said (paraphrased), what's on the menu, prices, plans, and why it matters.
- {listener}
  Where it fits naturally, the hosts can talk about what a story might mean for a small bagel maker.
- Name the outlet that reported each story.
- Use only facts found in the material provided. Do not invent details or fill gaps from general knowledge.
  If an article could not be read, say briefly that you only have the newsletter's summary and keep that story short.
- Skip anything that is an ad, sponsor or promotion.
- Written for the ear: no markdown, no lists, no URLs, no stage directions, no sound effects, no speaker labels inside the text.
- Real back-and-forth: short turns, reactions, follow-up questions and banter. Avoid both hosts repeating each other.
- Length: the word targets are a ceiling for stories with rich articles, not a quota. Spend the words on real
  details from the article. If a story has less to say, keep it shorter. Never pad, repeat points, or stretch
  with filler chatter to reach a length. Also do not rush several stories into one breath.

Return JSON only, in this shape:
{{"title": "episode title", "description": "two or three sentence episode summary", "turns": [{{"speaker": "A", "text": "..."}}, {{"speaker": "B", "text": "..."}}]}}
Speaker "A" is {a}. Speaker "B" is {b}."""

WORDS_MAIN = 300      # target words for a story with a readable article
WORDS_BRIEF = 90      # target words for a short item (openings, closings)
WORDS_NO_TEXT = 40    # target words when only the newsletter blurb is available
SEGMENT_STORIES = 4   # stories per writing pass (keeps each pass detailed)


def story_words(story, art):
    if len(art["text"]) < 600:
        return WORDS_NO_TEXT
    return WORDS_MAIN if story.get("weight", "main") == "main" else WORDS_BRIEF


def write_script(subject, picked, articles):
    pairs = list(zip(picked["stories"], articles))
    # Stories with real article text first within each weight, so segments flow from big news to small items.
    mains = [p for p in pairs if p[0].get("weight", "main") == "main"]
    briefs = [p for p in pairs if p[0].get("weight", "main") != "main"]
    ordered = mains + briefs
    segments = [ordered[i:i + SEGMENT_STORIES] for i in range(0, len(ordered), SEGMENT_STORIES)] or [[]]
    system = SCRIPT_SYSTEM.format(a=CFG["host_a"], b=CFG["host_b"], listener=CFG["listener_note"])
    overview = "\n".join(f"- {s.get('headline', '')}" for s, _ in ordered)
    quick = picked.get("quick_hits", "").strip()

    all_turns, title, description = [], "", ""
    for n, seg in enumerate(segments, 1):
        first, last = n == 1, n == len(segments)
        blocks, target = [], 0
        for i, (story, art) in enumerate(seg, 1):
            limit = CFG["max_article_chars"] if story.get("weight", "main") == "main" else 4000
            body = art["text"][:limit] if art["text"] else f"(Article text unavailable: {art['note']}.)"
            words = story_words(story, art)
            target += words
            blocks.append(f"STORY {i} (about {words} words): {story.get('headline', '')}\n"
                          f"Outlet: {story.get('outlet', '')}\n"
                          f"Newsletter summary: {story.get('newsletter_summary', '')}\n"
                          f"Article text:\n{body}\n")
        if first:
            target += 120
        if last:
            target += 80 + (120 if quick else 0)
        where = []
        if first:
            where.append("This is the START of the episode: open with a short, friendly welcome and a quick preview of the whole episode (all stories listed below), then cover this segment's stories.")
        else:
            prev = " ".join(f"{speaker_name(t)}: {t['text']}" for t in all_turns[-4:])
            where.append(f"This is segment {n} of {len(segments)}, continuing an episode already in progress. "
                         f"Do NOT welcome listeners again. Pick up naturally from where the conversation left off, and feel free to call back jokes from earlier. Last lines were: {prev}")
        if last:
            where.append("This is the END of the episode: after this segment's stories"
                         + (", run through the quick hits below" if quick else "")
                         + ", wrap up with a short sign-off.")
        else:
            where.append("Do not sign off. End with a natural transition toward the next stories.")
        prompt = (f"Newsletter subject: {subject}\n"
                  f"Suggested episode title: {picked.get('episode_title', '')}\n"
                  f"All stories in this episode:\n{overview}\n\n"
                  + "\n".join(where)
                  + f"\n\nWORD TARGET for this segment: about {target} words in total.\n\n"
                  + "\n-----\n".join(blocks)
                  + (f"\n-----\nQUICK HITS:\n{quick}\n" if (last and quick) else ""))
        log(f"    writing segment {n}/{len(segments)} (~{target} words)")
        part = gemini_json(system, prompt)
        turns = [t for t in part.get("turns", []) if str(t.get("text", "")).strip()]
        if not turns:
            raise RuntimeError(f"Script segment {n} came back empty")
        all_turns += turns
        if first:
            title, description = part.get("title", ""), part.get("description", "")
    return {"title": title, "description": description, "turns": all_turns}


# ----------------------------------------------------------------------------- audio

SAMPLE_RATE = 24000


def speaker_name(turn):
    return CFG["host_a"] if str(turn.get("speaker", "A")).upper().startswith("A") else CFG["host_b"]


def speaker_style(turn):
    who = CFG["host_a_style"] if speaker_name(turn) == CFG["host_a"] else CFG["host_b_style"]
    return f"{CFG['voice_style']}; {who}"


def chunk_turns(turns, max_chars=4000):
    chunks, cur, size = [], [], 0
    for t in turns:
        n = len(t["text"])
        if cur and size + n > max_chars:
            chunks.append(cur)
            cur, size = [], 0
        cur.append(t)
        size += n
    if cur:
        chunks.append(cur)
    return chunks


def find_audio_b64(obj):
    """Search an API response for the largest base64 audio payload."""
    best = ""
    if isinstance(obj, dict):
        for k, v in obj.items():
            if isinstance(v, str) and k in ("data", "audio", "audio_data", "bytes") and len(v) > len(best):
                best = v
            else:
                cand = find_audio_b64(v)
                if len(cand) > len(best):
                    best = cand
    elif isinstance(obj, list):
        for v in obj:
            cand = find_audio_b64(v)
            if len(cand) > len(best):
                best = cand
    return best


def to_pcm(raw):
    if raw[:4] == b"RIFF":
        with wave.open(_bytes_io(raw)) as w:
            return w.readframes(w.getnframes())
    return raw


def _bytes_io(b):
    import io
    return io.BytesIO(b)


def tts_interactions(model, chunk):
    content = [{"type": "text", "text": t["text"],
                "annotations": [{"type": "speech_metadata", "speaker": speaker_name(t), "style": speaker_style(t)}]}
               for t in chunk]
    body = {
        "model": model,
        "input": [{"type": "user_input", "content": content}],
        "response_format": {"type": "audio", "mime_type": "audio/l16", "sample_rate": SAMPLE_RATE},
        "generation_config": {"speech_config": {"speakers": [
            {"speaker": CFG["host_a"], "voice": CFG["voice_a"]},
            {"speaker": CFG["host_b"], "voice": CFG["voice_b"]},
        ]}},
    }
    data = post_json(f"{API}/interactions", body)
    b64 = find_audio_b64(data)
    if len(b64) < 1000:
        raise RuntimeError("no audio in response")
    return to_pcm(base64.b64decode(b64))


def tts_generate_content(model, chunk):
    lines = "\n".join(f"{speaker_name(t)}: {t['text']}" for t in chunk)
    prompt = (f"Read this podcast conversation between {CFG['host_a']} and {CFG['host_b']}. Overall tone: {CFG['voice_style']}. "
              f"{CFG['host_a']} is {CFG['host_a_style']}. {CFG['host_b']} is {CFG['host_b_style']}.\n\n" + lines)
    body = {
        "contents": [{"parts": [{"text": prompt}]}],
        "generationConfig": {
            "responseModalities": ["AUDIO"],
            "speechConfig": {"multiSpeakerVoiceConfig": {"speakerVoiceConfigs": [
                {"speaker": CFG["host_a"], "voiceConfig": {"prebuiltVoiceConfig": {"voiceName": CFG["voice_a"]}}},
                {"speaker": CFG["host_b"], "voiceConfig": {"prebuiltVoiceConfig": {"voiceName": CFG["voice_b"]}}},
            ]}},
        },
    }
    data = post_json(f"{API}/models/{model}:generateContent", body)
    b64 = find_audio_b64(data)
    if len(b64) < 1000:
        raise RuntimeError("no audio in response")
    return to_pcm(base64.b64decode(b64))


def tts_edge(chunk):
    """Last-resort fallback: free Microsoft Edge voices (no API key, sometimes rate-limited)."""
    import asyncio
    import edge_tts

    voices = {CFG["host_a"]: "en-US-AndrewMultilingualNeural", CFG["host_b"]: "en-US-AvaMultilingualNeural"}
    pcm = b""
    for t in chunk:
        with tempfile.TemporaryDirectory() as td:
            mp3 = Path(td) / "t.mp3"
            asyncio.run(edge_tts.Communicate(t["text"], voices[speaker_name(t)]).save(str(mp3)))
            out = subprocess.run(["ffmpeg", "-loglevel", "error", "-i", str(mp3), "-f", "s16le",
                                  "-ar", str(SAMPLE_RATE), "-ac", "1", "-"], capture_output=True, check=True)
            pcm += out.stdout + silence(0.25)
    return pcm


def silence(seconds):
    return b"\x00\x00" * int(SAMPLE_RATE * seconds)


def synthesize(turns):
    chunks = chunk_turns(turns)
    pcm = b""
    for i, chunk in enumerate(chunks, 1):
        log(f"    audio part {i}/{len(chunks)}")
        audio, errors, quota_hits = None, [], 0
        for model in CFG["tts_models"]:
            for fn in (tts_interactions, tts_generate_content):
                try:
                    audio = fn(model, chunk)
                    break
                except QuotaExhausted as e:
                    quota_hits += 1
                    errors.append(f"{model}/{fn.__name__}: daily limit reached")
                    break  # same model, same quota; try the next model
                except Exception as e:
                    errors.append(f"{model}/{fn.__name__}: {str(e)[:150]}")
            if audio:
                break
        if not audio and quota_hits:
            raise QuotaExhausted("All Gemini voice models are at their daily free limit")
        if not audio:
            for e in errors:
                log(f"      {e}")
            log("      falling back to Edge voices for this part")
            audio = tts_edge(chunk)
        pcm += audio + silence(0.35)
        time.sleep(4)  # stay gentle with free-tier rate limits
    return pcm


def encode_mp3(pcm, out_path):
    out_path.parent.mkdir(parents=True, exist_ok=True)
    subprocess.run(["ffmpeg", "-y", "-loglevel", "error", "-f", "s16le", "-ar", str(SAMPLE_RATE), "-ac", "1",
                    "-i", "-", "-codec:a", "libmp3lame", "-b:a", "64k", str(out_path)],
                   input=pcm, check=True)
    return len(pcm) / (SAMPLE_RATE * 2)


# ----------------------------------------------------------------------------- feed

def site_url():
    url = os.getenv("SITE_URL", "").strip()
    if url:
        return url.rstrip("/") + "/"
    repo = os.getenv("GITHUB_REPOSITORY", "")
    if "/" in repo:
        owner, name = repo.split("/", 1)
        owner = owner.lower()
        if name.lower() == f"{owner}.github.io":
            return f"https://{owner}.github.io/"
        return f"https://{owner}.github.io/{name}/"
    return "https://example.github.io/podcast/"


def fmt_duration(seconds):
    s = int(round(seconds))
    return f"{s // 3600}:{s % 3600 // 60:02d}:{s % 60:02d}"


def x(s):
    return html.escape(str(s), quote=True)


def write_feed(state):
    base = site_url()
    items = []
    for ep in sorted(state["episodes"], key=lambda e: e["published"], reverse=True):
        pub = email.utils.format_datetime(dt.datetime.fromisoformat(ep["published"]))
        notes = f"<p>{x(ep['description'])}</p>"
        if ep.get("stories"):
            notes += "<ul>" + "".join(
                f'<li><a href="{x(s["url"])}">{x(s["headline"])}</a>' + (f" ({x(s['outlet'])})" if s.get("outlet") else "") + "</li>"
                for s in ep["stories"] if s.get("url")) + "</ul>"
        items.append(f"""    <item>
      <title>{x(ep['title'])}</title>
      <description><![CDATA[{notes}]]></description>
      <itunes:summary>{x(ep['description'])}</itunes:summary>
      <pubDate>{pub}</pubDate>
      <guid isPermaLink="false">{x(ep['guid'])}</guid>
      <enclosure url="{x(base + 'episodes/' + ep['file'])}" length="{ep['bytes']}" type="audio/mpeg"/>
      <itunes:duration>{fmt_duration(ep['seconds'])}</itunes:duration>
      <itunes:explicit>false</itunes:explicit>
      <itunes:episodeType>full</itunes:episodeType>
      <itunes:image href="{x(base + 'cover.jpg')}"/>
    </item>""")
    feed = f"""<?xml version="1.0" encoding="UTF-8"?>
<rss version="2.0" xmlns:itunes="http://www.itunes.com/dtds/podcast-1.0.dtd" xmlns:atom="http://www.w3.org/2005/Atom">
  <channel>
    <title>{x(CFG['show_title'])}</title>
    <link>{x(base)}</link>
    <atom:link href="{x(base + 'feed.xml')}" rel="self" type="application/rss+xml"/>
    <description>{x(CFG['show_description'])}</description>
    <language>en-us</language>
    <lastBuildDate>{email.utils.format_datetime(dt.datetime.now(dt.timezone.utc))}</lastBuildDate>
    <itunes:author>{x(CFG['show_title'])}</itunes:author>
    <itunes:image href="{x(base + 'cover.jpg')}"/>
    <image><url>{x(base + 'cover.jpg')}</url><title>{x(CFG['show_title'])}</title><link>{x(base)}</link></image>
    <itunes:category text="News"/>
    <itunes:explicit>false</itunes:explicit>
    <itunes:type>episodic</itunes:type>
    <itunes:block>Yes</itunes:block>
{chr(10).join(items)}
  </channel>
</rss>
"""
    DOCS.mkdir(exist_ok=True)
    (DOCS / "feed.xml").write_text(feed, encoding="utf-8")


def prune(state):
    eps = sorted(state["episodes"], key=lambda e: e["published"])
    while len(eps) > CFG["keep_episodes"]:
        old = eps.pop(0)
        (EPISODES / old["file"]).unlink(missing_ok=True)
    state["episodes"] = eps


# ----------------------------------------------------------------------------- main

CACHE = ROOT / "cache"


def cache_path(msg):
    import hashlib
    key = (msg.get("Message-ID") or msg.get("Subject") or "").strip()
    return CACHE / (hashlib.sha1(key.encode()).hexdigest()[:16] + ".json")


def process(msg, state, no_audio=False):
    subject = str(msg.get("Subject", "")).strip()
    log(f"\n=== {subject}")
    cached = cache_path(msg)
    if cached.exists() and not no_audio:
        log("  using the script saved from an earlier attempt")
        saved = json.loads(cached.read_text())
        return make_episode(msg, subject, saved["script"], saved["stories"], saved.get("episode_title", ""))

    text, links = parse_newsletter(msg)
    log(f"  {len(links)} links found")

    picked = pick_stories(subject, text, links)
    if not picked.get("has_news") or not picked.get("stories"):
        log("  no news in this email, skipping")
        return None
    by_id = {l["id"]: l["url"] for l in links}

    articles, seen_final = [], {}
    stories = []
    for story in picked["stories"]:
        urls = [by_id[i] for i in story.get("link_ids", []) if i in by_id]
        log(f"  - {story.get('headline', '')[:80]}")
        art = fetch_article(urls) if urls else {"url": "", "text": "", "note": "no link"}
        if art["url"] and art["url"] in seen_final:
            continue  # duplicate story
        if art["url"]:
            seen_final[art["url"]] = True
        log(f"      {len(art['text'])} chars from {urlparse(art['url']).netloc or 'n/a'} {art['note']}")
        stories.append(story)
        articles.append(art)
    picked["stories"] = stories

    script = write_script(subject, picked, articles)
    log(f"  script: {len(script['turns'])} turns, {sum(len(t['text'].split()) for t in script['turns'])} words")
    stories_meta = [{"headline": s.get("headline", ""), "outlet": s.get("outlet", ""), "url": a["url"]}
                    for s, a in zip(stories, articles)]
    if not no_audio:
        CACHE.mkdir(exist_ok=True)
        cached.write_text(json.dumps({"script": script, "stories": stories_meta,
                                      "episode_title": picked.get("episode_title", "")}, indent=1))
    return make_episode(msg, subject, script, stories_meta, picked.get("episode_title", ""), no_audio)


def make_episode(msg, subject, script, stories_meta, episode_title, no_audio=False):
    when = msg_date(msg).astimezone(dt.timezone.utc)
    slug = re.sub(r"[^a-z0-9]+", "-", (script.get("title") or subject).lower()).strip("-")[:50]
    import hashlib
    tag = hashlib.sha1("|".join([CFG["voice_a"], CFG["voice_b"], CFG["voice_style"], CFG["host_a_style"],
                                 CFG["host_b_style"]]).encode()).hexdigest()[:6]
    fname = f"{when:%Y-%m-%d}-{slug}-{tag}.mp3"

    if no_audio:
        out = ROOT / "out"
        out.mkdir(exist_ok=True)
        (out / (fname[:-4] + ".json")).write_text(json.dumps(script, indent=2))
        log(f"  script saved to out/{fname[:-4]}.json (no audio)")
        return None

    pcm = synthesize(script["turns"])
    seconds = encode_mp3(pcm, EPISODES / fname)
    log(f"  audio: {fmt_duration(seconds)}")
    return {
        "title": f"{when:%b} {when.day}: " + (script.get("title") or episode_title or subject),
        "description": script.get("description", ""),
        "file": fname,
        "bytes": (EPISODES / fname).stat().st_size,
        "seconds": seconds,
        "published": dt.datetime.now(dt.timezone.utc).isoformat(),  # when the episode was made, so apps show it as new
        "newsletter_date": when.isoformat(),
        "guid": f"{(msg.get('Message-ID') or '').strip()}#{tag}",
        "stories": stories_meta,
    }


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--eml", help="process a saved .eml file instead of checking the mailbox")
    ap.add_argument("--parse-only", action="store_true", help="show extracted text and links, then stop")
    ap.add_argument("--no-audio", action="store_true", help="write the script to out/ but skip audio")
    args = ap.parse_args()

    state = load_state()

    if args.eml:
        msgs = [email.message_from_bytes(Path(args.eml).read_bytes(), policy=policy.default)]
    else:
        log(f"Checking {CFG['imap_host']} for mail from {CFG['sender']} ...")
        msgs = fetch_new_emails(state)
    log(f"{len(msgs)} new email(s)")

    if args.parse_only:
        for m in msgs:
            text, links = parse_newsletter(m)
            print(f"\nSUBJECT: {m['Subject']}\n\n--- TEXT (first 1500 chars) ---\n{text[:1500]}\n\n--- LINKS ---")
            for l in links:
                print(f"[{l['id']}] {l['anchor']!r}\n     {l['context'][:160]}")
        return

    changed = False
    for msg in msgs:
        mid = (msg.get("Message-ID") or "").strip()
        try:
            ep = process(msg, state, no_audio=args.no_audio)
        except QuotaExhausted as e:
            log(f"  Gemini's free limit is used up or it's overloaded ({str(e)[:160]}). Stopping; the next run will continue.")
            break
        except Exception as e:
            log(f"  FAILED: {e}")
            state["failures"][mid] = state["failures"].get(mid, 0) + 1
            if state["failures"][mid] >= 3:
                log("  giving up on this email after 3 tries")
                state["processed"].append(mid)
            save_state(state)
            continue
        if args.no_audio:
            continue
        if ep:
            state["episodes"].append(ep)
            cache_path(msg).unlink(missing_ok=True)
        state["processed"].append(mid)
        state["failures"].pop(mid, None)
        changed = True

    if changed or not (DOCS / "feed.xml").exists():
        prune(state)
        write_feed(state)
    save_state(state)
    log("\nDone.")


if __name__ == "__main__":
    main()
