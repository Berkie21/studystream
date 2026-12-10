#!/usr/bin/env python3
"""
StudyStream - prototype backend for a live, pay-per-question tutoring platform.

Standard library only. In-memory state (restarting the server wipes everything).
Money is fake "credits" - no real payments anywhere in this code.

Run:  python3 server.py        then open http://localhost:8765
"""

import json
import os
import random
import re
import urllib.error
import urllib.request
import threading
import time
import uuid
from http.server import ThreadingHTTPServer, BaseHTTPRequestHandler
from urllib.parse import urlparse, parse_qs

HERE = os.path.dirname(os.path.abspath(__file__))
PORT = int(os.environ.get("PORT", "8765"))

PLATFORM_FEE = 0.20       # platform's cut of each answered bounty
START_CREDITS = 500       # demo wallet
MAX_EVENTS = 400          # per-room ring buffer
VIEWER_TIMEOUT = 20.0     # seconds without a poll before a viewer is dropped

# Who may go live. Set these in the host's environment (on Render:
# Settings -> Environment). OWNER_KEY unlocks the host controls; TUTOR_CODES is
# a comma-separated list of invite codes you hand to people you have vetted.
OWNER_KEY = os.environ.get("OWNER_KEY") or uuid.uuid4().hex[:10]
OWNER_KEY_SET = bool(os.environ.get("OWNER_KEY"))
TUTOR_CODES = {c.strip() for c in os.environ.get("TUTOR_CODES", "").split(",") if c.strip()}

LOCK = threading.Lock()
USERS = {}                # uid -> user
ROOMS = {}                # rid -> room
PENDING = {}              # uid -> people asking the host for permission to stream


def now():
    return time.time()


# ------------------------------------------------------------------ moderation
#
# Three levels, because "bad words" and "cruelty" are not the same problem:
#   mask   - ordinary swearing. The message still posts, the word is starred out.
#   block  - aimed at hurting someone else. The message never posts.
#   flag   - someone sounding like they are struggling. It posts (silencing a
#            person in distress helps nobody) but the host is told quietly and
#            the sender gets a kind note.
#
# This is a word list, which is the weakest kind of filter: someone determined
# to get round it will. It stops casual abuse, not a committed troll. Real
# platforms pair a list like this with human moderators and a report button.

MASK_WORDS = [
    "fuck", "shit", "bitch", "bastard", "asshole", "dickhead", "prick",
    "cunt", "wanker", "bollocks", "twat", "slut", "whore", "piss", "crap",
]

# Add a maintained slur list here (e.g. the LDNOOBW list on GitHub) before
# putting this in front of real students. Deliberately empty, not an oversight.
SLUR_WORDS = []

BLOCK_PATTERNS = [
    r"\bk+y+s+\b",
    r"\bkill\s*(your\s*self|urself|yrself)\b",
    r"\b(go|just)\s+die\b",
    r"\byou\s+should\s+(die|kill)\b",
    r"\bnobody\s+(likes|wants)\s+you\b",
    r"\bno\s*one\s+(likes|wants)\s+you\b",
    r"\b(you'?re|you\s+are|ur)\s+(so\s+|such\s+an?\s+|an?\s+|just\s+an?\s+)?"
    r"(stupid|dumb|retard\w*|idiot|worthless|pathetic|useless|trash|garbage|loser|ugly|fat)\b",
    r"\bi'?ll\s+(hurt|kill|beat)\s+you\b",
    r"\bi\s+will\s+(hurt|kill|beat)\s+you\b",
    r"\bshut\s+up\s+(stupid|idiot|loser)\b",
]

CONCERN_PATTERNS = [
    r"\bi\s+(want|wanna|need)\s+to\s+die\b",
    r"\bi\s+(want|wanna)\s+to\s+kill\s+my\s*self\b",
    r"\bkill\s+my\s*self\b",
    r"\bi\s+hate\s+my\s*self\b",
    r"\bend\s+it\s+all\b",
    r"\bno\s+reason\s+to\s+live\b",
    r"\bi'?m\s+worthless\b",
]

CONCERN_NOTE = ("That sounded like a rough moment, and it was posted as written. "
                "If it was more than exam stress, please talk to someone you "
                "trust, or your university's counselling service.")

_LEET = {"a": "[a@4]", "b": "[b8]", "e": "[e3]", "g": "[g9]", "i": "[i1!|]",
         "l": "[l1|]", "o": "[o0]", "s": "[s5$]", "t": "[t7]"}


def _fuzzy(word):
    """f-u-c-k also catches fuuuck, f@ck, sh1t: one char class per letter, repeatable."""
    return "".join(_LEET.get(c, re.escape(c)) + "+" for c in word)


# Trailing suffixes so "fucking", "shitty" and "bitches" are caught too.
_SUFFIX = r"(?:ing|in|ed|er|ers|es|s|y|ty|head)?"
_MASK_RE = [re.compile(r"\b(" + _fuzzy(w) + _SUFFIX + r")\b", re.I)
            for w in MASK_WORDS + SLUR_WORDS]
_BLOCK_RE = [re.compile(p, re.I) for p in BLOCK_PATTERNS]
_CONCERN_RE = [re.compile(p, re.I) for p in CONCERN_PATTERNS]


def moderate(text):
    """-> {action: allow|mask|block|flag, text, reason}. Concern wins over block
    so 'I want to kill myself' is never treated as an attack on someone else."""
    if not text:
        return {"action": "allow", "text": text, "reason": ""}
    flat = re.sub(r"[^a-z0-9\s']", " ", text.lower())
    flat = re.sub(r"\s+", " ", flat)

    concerned = any(r.search(flat) for r in _CONCERN_RE)

    if not concerned:
        for r in _BLOCK_RE:
            if r.search(flat):
                return {"action": "block", "text": text,
                        "reason": "That reads as aimed at hurting someone, so it "
                                  "was not posted. Disagree with the answer, not "
                                  "the person."}

    cleaned, masked = text, False
    for r in _MASK_RE:
        cleaned, n = r.subn(lambda m: m.group(0)[0] + "*" * (len(m.group(0)) - 1), cleaned)
        masked = masked or n > 0

    if concerned:
        return {"action": "flag", "text": cleaned, "reason": CONCERN_NOTE}
    if masked:
        return {"action": "mask", "text": cleaned, "reason": "Language filtered."}
    return {"action": "allow", "text": cleaned, "reason": ""}


def nid(prefix):
    return prefix + uuid.uuid4().hex[:8]


# ---------------------------------------------------------------- state helpers

def make_user(name, credits=START_CREDITS):
    uid = nid("u_")
    USERS[uid] = {"uid": uid, "name": name, "credits": credits,
                  "earned": 0, "spent": 0, "answered": 0,
                  "can_stream": False,   # nobody may go live until the host says so
                  "is_owner": False,
                  "strikes": 0,          # blocked messages, for the monitor
                  "notes": [],
                  "muted_until": 0}
    return USERS[uid]


def push(room, ev):
    room["seq"] += 1
    ev["seq"] = room["seq"]
    ev["t"] = now()
    room["events"].append(ev)
    if len(room["events"]) > MAX_EVENTS:
        del room["events"][:-MAX_EVENTS]
    return ev


def prune_viewers(room):
    cutoff = now() - VIEWER_TIMEOUT
    for uid, seen in list(room["viewers"].items()):
        if seen < cutoff:
            del room["viewers"][uid]
            name = USERS.get(uid, {}).get("name", "someone")
            push(room, {"type": "system", "text": name + " left"})


def q_sort_key(q):
    # Price buys priority, but waiting also earns priority so cheap questions
    # are not starved forever: +1 credit of effective bounty per minute waited.
    waited = (now() - q["asked_at"]) / 60.0
    return (-(q["bounty"] + waited), q["asked_at"])


def open_questions(room):
    qs = [q for q in room["questions"] if q["state"] == "open"]
    qs.sort(key=q_sort_key)
    return qs


def room_public(room):
    prune_viewers(room)
    qs = open_questions(room)
    elapsed = max(now() - room["created"], 1.0)
    return {
        "id": room["id"],
        "title": room["title"],
        "subject": room["subject"],
        "rate": room["rate"],
        "tutor": room["tutor"],
        "live": room["live"],
        "viewers": len(room["viewers"]),
        "viewer_names": [USERS.get(u, {}).get("name", "?") for u in room["viewers"]],
        "open_questions": len(qs),
        "pot": sum(q["bounty"] for q in qs),
        "created": room["created"],
        "stats": dict(room["stats"],
                      minutes=round(elapsed / 60.0, 1),
                      # clamped so a 20-second-old room cannot claim 100k cr/hour
                      per_hour=round(room["stats"]["tutor_net"] /
                                     (max(elapsed, 300.0) / 3600.0), 1)),
        "questions": [
            {k: q[k] for k in ("id", "name", "text", "bounty", "state",
                               "asked_at", "answered_at", "answer", "uid")}
            for q in room["questions"]
        ],
    }


# ---------------------------------------------------------------------- actions

def h_signin(d):
    name = (d.get("name") or "").strip()[:24] or "Anon"
    m = moderate(name)
    if m["action"] == "block":
        return {"error": "Please pick a different name."}
    u = make_user(m["text"])
    return {"me": u, "owner_key_set": OWNER_KEY_SET}


def h_me(d):
    u = USERS.get(d.get("uid"))
    if not u:
        return {"error": "unknown user"}
    return {"me": u}


def h_rooms(d):
    rooms = [room_public(r) for r in ROOMS.values() if r["live"]]
    rooms.sort(key=lambda r: (-r["viewers"], -r["created"]))
    return {"rooms": rooms}


def h_create(d):
    u = USERS.get(d.get("uid"))
    if not u:
        return {"error": "unknown user"}
    if not u.get("can_stream"):
        return {"error": "You need the host's permission to go live. "
                         "Enter a tutor code, or ask the host to approve you."}
    title = moderate((d.get("title") or "Study session"))
    subject = moderate((d.get("subject") or "General"))
    if "block" in (title["action"], subject["action"]):
        return {"error": "Please reword the session title."}
    d = dict(d, title=title["text"], subject=subject["text"])
    rid = nid("r_")
    ROOMS[rid] = {
        "id": rid,
        "title": (d.get("title") or "Study session").strip()[:80],
        "subject": (d.get("subject") or "General").strip()[:40],
        "rate": max(1, min(500, int(d.get("rate") or 10))),
        "tutor": {"uid": u["uid"], "name": u["name"]},
        "live": True,
        "created": now(),
        "tutor_last_seen": now(),
        "seq": 0,
        "events": [],
        "viewers": {},
        "questions": [],
        "stats": {"answered": 0, "gross": 0, "tutor_net": 0, "fees": 0, "tips": 0},
    }
    push(ROOMS[rid], {"type": "system", "text": u["name"] + " went live"})
    return {"room": room_public(ROOMS[rid])}


def h_join(d):
    room = ROOMS.get(d.get("room"))
    u = USERS.get(d.get("uid"))
    if not room or not u:
        return {"error": "no such room"}
    if u["uid"] != room["tutor"]["uid"] and u["uid"] not in room["viewers"]:
        push(room, {"type": "system", "text": u["name"] + " joined"})
        push(room, {"type": "joined", "uid": u["uid"], "name": u["name"]})
    room["viewers"][u["uid"]] = now()
    return {"room": room_public(room), "seq": room["seq"]}


def h_leave(d):
    room = ROOMS.get(d.get("room"))
    u = USERS.get(d.get("uid"))
    if not room or not u:
        return {"ok": True}
    if u["uid"] in room["viewers"]:
        del room["viewers"][u["uid"]]
        push(room, {"type": "system", "text": u["name"] + " left"})
        push(room, {"type": "left", "uid": u["uid"]})
    return {"ok": True}


def h_chat(d):
    room = ROOMS.get(d.get("room"))
    u = USERS.get(d.get("uid"))
    text = (d.get("text") or "").strip()[:400]
    if not room or not u or not text:
        return {"error": "bad chat"}
    left = muted(u)
    if left:
        return {"error": "You are muted for another %d seconds." % left}
    m = moderate(text)
    if m["action"] == "block":
        if register_strike(room, u, "chat"):
            return {"error": "That was blocked, and repeated blocked messages have "
                             "muted you for %d minutes." % int(MUTE_FOR / 60)}
        return {"error": m["reason"]}
    touch_tutor(room, u["uid"])
    ev = push(room, {"type": "chat", "uid": u["uid"], "name": u["name"], "text": m["text"],
                     "tutor": u["uid"] == room["tutor"]["uid"]})
    ai_queue(room, u, ev["seq"], m["text"])
    if m["action"] == "flag":
        flag_to_host(room, u, m["text"])
        return {"ok": True, "notice": m["reason"]}
    return {"ok": True}


def h_ask(d):
    room = ROOMS.get(d.get("room"))
    u = USERS.get(d.get("uid"))
    text = (d.get("text") or "").strip()[:600]
    if not room or not u or not text:
        return {"error": "bad question"}
    left = muted(u)
    if left:
        return {"error": "You are muted for another %d seconds." % left}
    m = moderate(text)
    if m["action"] == "block":
        register_strike(room, u, "question")
        return {"error": m["reason"]}
    text = m["text"]
    try:
        bounty = int(d.get("bounty") or 0)
    except (TypeError, ValueError):
        return {"error": "bad bounty"}
    if bounty < room["rate"]:
        return {"error": "minimum for this room is %d credits" % room["rate"]}
    if u["credits"] < bounty:
        return {"error": "not enough credits (you have %d)" % u["credits"]}
    u["credits"] -= bounty          # held in escrow until answered or withdrawn
    q = {"id": nid("q_"), "uid": u["uid"], "name": u["name"], "text": text,
         "bounty": bounty, "state": "open", "asked_at": now(),
         "answered_at": None, "answer": None}
    room["questions"].append(q)
    push(room, {"type": "question", "q": q})
    ai_queue(room, u, 0, text)
    notify(room["tutor"]["uid"], "question",
           "%s asked a question worth %d cr in %s" % (u["name"], q["bounty"], room["title"]),
           room["id"])
    if m["action"] == "flag":
        flag_to_host(room, u, text)
        return {"ok": True, "me": u, "notice": m["reason"]}
    return {"ok": True, "me": u}


def h_boost(d):
    """Bump your own question up the queue by adding credits to its bounty."""
    room = ROOMS.get(d.get("room"))
    u = USERS.get(d.get("uid"))
    if not room or not u:
        return {"error": "bad boost"}
    try:
        amount = max(1, int(d.get("amount") or 0))
    except (TypeError, ValueError):
        return {"error": "bad amount"}
    for q in room["questions"]:
        if q["id"] == d.get("qid") and q["state"] == "open":
            if q["uid"] != u["uid"]:
                return {"error": "not your question"}
            if u["credits"] < amount:
                return {"error": "not enough credits"}
            u["credits"] -= amount
            q["bounty"] += amount
            push(room, {"type": "boost", "qid": q["id"], "name": u["name"],
                        "amount": amount, "bounty": q["bounty"]})
            return {"ok": True, "me": u}
    return {"error": "question not open"}


def h_withdraw(d):
    room = ROOMS.get(d.get("room"))
    u = USERS.get(d.get("uid"))
    if not room or not u:
        return {"error": "bad withdraw"}
    for q in room["questions"]:
        if q["id"] == d.get("qid") and q["state"] == "open" and q["uid"] == u["uid"]:
            q["state"] = "withdrawn"
            u["credits"] += q["bounty"]      # escrow refunded in full
            push(room, {"type": "withdrawn", "qid": q["id"], "name": u["name"]})
            return {"ok": True, "me": u}
    return {"error": "question not open"}


def touch_tutor(room, uid):
    if room and room["tutor"]["uid"] == uid:
        room["tutor_last_seen"] = now()


def h_answer(d):
    """Tutor marks a question answered; escrow is released, platform takes a cut."""
    room = ROOMS.get(d.get("room"))
    u = USERS.get(d.get("uid"))
    if not room or not u or u["uid"] != room["tutor"]["uid"]:
        return {"error": "only the tutor can answer"}
    touch_tutor(room, u["uid"])
    note = moderate((d.get("text") or "").strip()[:600])   # tutors get filtered too
    if note["action"] == "block":
        return {"error": note["reason"]}
    d = dict(d, text=note["text"])
    for q in room["questions"]:
        if q["id"] == d.get("qid") and q["state"] == "open":
            fee = int(round(q["bounty"] * PLATFORM_FEE))
            net = q["bounty"] - fee
            q["state"] = "answered"
            q["answered_at"] = now()
            q["answer"] = (d.get("text") or "").strip()[:600] or "(answered live on stream)"
            u["credits"] += net
            u["earned"] += net
            u["answered"] += 1
            notify(q["uid"], "answered",
                   "%s answered your question in %s (%d cr released)"
                   % (u["name"], room["title"], q["bounty"]), room["id"])
            st = room["stats"]
            st["answered"] += 1
            st["gross"] += q["bounty"]
            st["tutor_net"] += net
            st["fees"] += fee
            push(room, {"type": "answered", "q": q, "net": net, "fee": fee,
                        "tutor": room["tutor"]["name"]})
            return {"ok": True, "me": u}
    return {"error": "question not open"}


def h_tip(d):
    room = ROOMS.get(d.get("room"))
    u = USERS.get(d.get("uid"))
    if not room or not u:
        return {"error": "bad tip"}
    try:
        amount = max(1, int(d.get("amount") or 0))
    except (TypeError, ValueError):
        return {"error": "bad amount"}
    if u["credits"] < amount:
        return {"error": "not enough credits"}
    tutor = USERS.get(room["tutor"]["uid"])
    u["credits"] -= amount
    fee = int(round(amount * PLATFORM_FEE))
    if tutor:
        tutor["credits"] += amount - fee
        tutor["earned"] += amount - fee
    room["stats"]["tips"] += amount - fee
    room["stats"]["fees"] += fee
    push(room, {"type": "tip", "name": u["name"], "amount": amount})
    return {"ok": True, "me": u}


def h_end(d):
    room = ROOMS.get(d.get("room"))
    u = USERS.get(d.get("uid"))
    if not room or not u or u["uid"] != room["tutor"]["uid"]:
        return {"error": "only the tutor can end the stream"}
    for q in room["questions"]:
        if q["state"] == "open":
            q["state"] = "withdrawn"
            asker = USERS.get(q["uid"])
            if asker:
                asker["credits"] += q["bounty"]   # refund anything unanswered
    room["live"] = False
    push(room, {"type": "ended", "text": "Stream ended"})
    return {"ok": True}


# ------------------------------------------------------- the model reviewer
#
# The word list is the first pass and it is dumb on purpose: instant, free, and
# it only catches what it was told about. This is the second pass. Every message
# that got past the rules is sent to a language model, which answers with one
# word. If it says ABUSE the message is pulled back out of the room; if it says
# DISTRESS the tutor is told quietly.
#
# It runs AFTER the message posts, in a background thread, so chat stays instant
# and a slow or failed API call can never stop someone talking. The trade-off is
# honest and visible: a nasty message can sit on screen for a second or two
# before it disappears.
#
# No key set means this whole section is skipped and the rules run alone. Set
# ANTHROPIC_API_KEY where the server runs to turn it on. It costs money per
# message - a fraction of a cent with the small model, but not zero.

AI_KEY = os.environ.get("ANTHROPIC_API_KEY", "")
AI_MODEL = os.environ.get("MODERATION_MODEL", "claude-haiku-5-5")
AI_ON = bool(AI_KEY)
AI_MAX_PER_MIN = int(os.environ.get("MODERATION_MAX_PER_MIN", "60") or 60)
AI_MIN_CHARS = 8
# Overridable so you can point this at a proxy, or at a stub while testing.
AI_URL = os.environ.get("MODERATION_URL", "https://api.anthropic.com/v1/messages")
_ai_calls = []          # timestamps, for the budget
_ai_stats = {"checked": 0, "pulled": 0, "distress": 0, "errors": 0}

AI_SYSTEM = (
    "You moderate the live chat of a university study room. You will be shown one "
    "message. Reply with exactly one word and nothing else.\n\n"
    "ABUSE - it degrades, threatens, sexualises or harasses a person, or is a slur. "
    "Judge the target, not the vocabulary.\n"
    "DISTRESS - the writer sounds like they may be in real crisis or thinking about "
    "harming themselves.\n"
    "OK - anything else. Swearing out of frustration is OK. Saying the course, the "
    "question, the textbook or an answer is stupid is OK. Blunt disagreement is OK.\n\n"
    "When unsure, answer OK."
)


def ai_budget_ok():
    t = now()
    del _ai_calls[:max(0, len(_ai_calls) - 500)]
    recent = [x for x in _ai_calls if t - x < 60]
    _ai_calls[:] = recent
    if len(recent) >= AI_MAX_PER_MIN:
        return False
    _ai_calls.append(t)
    return True


def ai_review(text):
    """-> 'ok' | 'abuse' | 'distress'. Any failure answers 'ok': a moderator that
    breaks must not become a moderator that silences everyone."""
    body = json.dumps({
        "model": AI_MODEL,
        "max_tokens": 8,
        "system": AI_SYSTEM,
        "messages": [{"role": "user", "content": text}],
    }).encode("utf-8")
    req = urllib.request.Request(
        AI_URL, data=body,
        headers={"content-type": "application/json",
                 "x-api-key": AI_KEY,
                 "anthropic-version": "2023-06-01"})
    try:
        with urllib.request.urlopen(req, timeout=12) as r:
            out = json.loads(r.read().decode("utf-8"))
        parts = out.get("content") or []
        word = (parts[0].get("text", "") if parts else "").strip().lower()
    except Exception as e:
        _ai_stats["errors"] += 1
        print("moderation call failed: %r" % (e,), flush=True)
        return "ok"
    if word.startswith("abuse"):
        return "abuse"
    if word.startswith("distress"):
        return "distress"
    return "ok"


def ai_check(rid, uid, seq, text):
    """Runs in its own thread, after the message is already on screen."""
    verdict = ai_review(text)
    _ai_stats["checked"] += 1
    if verdict == "ok":
        return
    with LOCK:
        room = ROOMS.get(rid)
        user = USERS.get(uid)
        if not room or not user:
            return
        if verdict == "abuse":
            _ai_stats["pulled"] += 1
            push(room, {"type": "retract", "ref": seq,
                        "why": "removed by the moderator"})
            bot_say(room, "A message from %s was removed." % user["name"])
            alert(room, "Model pulled a message from %s that the word list missed: %s"
                        % (user["name"], text[:80]), "abuse")
            notify(user["uid"], "removed",
                   "A message of yours was removed by the moderator.")
            register_strike(None, user, "model review")
        else:
            _ai_stats["distress"] += 1
            flag_to_host(room, user, text)
            notify(user["uid"], "care", CONCERN_NOTE)


def ai_queue(room, user, seq, text):
    if not AI_ON or len(text) < AI_MIN_CHARS or not ai_budget_ok():
        return
    threading.Thread(target=ai_check,
                     args=(room["id"], user["uid"], seq, text), daemon=True).start()


# --------------------------------------------------------------- room monitor
#
# A watcher that sits in every live room and speaks up when something looks
# wrong. It is RULES, not a language model: it counts, times and compares. That
# is worth being straight about - it cannot read tone, sarcasm or context, and
# it will never catch something clever. It catches the things that are actually
# measurable: a queue nobody is working, a tutor who has gone quiet, and someone
# who keeps trying to post abuse.
#
# To make this genuinely intelligent you would call a language model from
# review_room() below. That needs an API key and costs money per call, which is
# why this version does not.

MONITOR_EVERY = 20.0       # seconds between sweeps
STALE_QUESTION = 8 * 60    # a paid question ignored this long is a problem
TUTOR_QUIET = 10 * 60      # a tutor silent this long may have walked away
MUTE_AFTER_STRIKES = 3
MUTE_FOR = 5 * 60

ALERTS = []                # what the host sees in their panel


def alert(room, text, kind="watch"):
    ALERTS.append({"at": now(), "room": room["id"], "title": room["title"],
                   "text": text, "kind": kind})
    del ALERTS[:-40]
    notify_owners(kind, "%s: %s" % (room["title"], text), room["id"])


def bot_say(room, text):
    """The monitor speaking in the room, where everyone can see it."""
    push(room, {"type": "chat", "uid": "monitor", "name": "Room Monitor",
                "text": text, "bot": True})


def review_room(room):
    """One room, one sweep. Caller holds the lock."""
    t = now()
    last = room.setdefault("_monitor", {})

    # 1. paid questions nobody is working through
    open_qs = [q for q in room["questions"] if q["state"] == "open"]
    oldest = min([q["asked_at"] for q in open_qs], default=None)
    if oldest and t - oldest > STALE_QUESTION and t - last.get("stale", 0) > 300:
        last["stale"] = t
        mins = int((t - oldest) / 60)
        alert(room, "%d question(s) waiting, oldest %d min, credits held in escrow"
                    % (len(open_qs), mins), "queue")
        bot_say(room, "There %s %d question%s still waiting - the oldest is %d minutes old."
                      % ("is" if len(open_qs) == 1 else "are", len(open_qs),
                         "" if len(open_qs) == 1 else "s", mins))

    # 2. a tutor who has gone quiet while people are watching
    quiet_for = t - room.get("tutor_last_seen", room["created"])
    if (quiet_for > TUTOR_QUIET and room["viewers"] and
            t - last.get("quiet", 0) > 600):
        last["quiet"] = t
        alert(room, "Tutor has not said or answered anything for %d min while %d "
                    "are watching" % (int(quiet_for / 60), len(room["viewers"])), "away")
        bot_say(room, "Checking in - the tutor has been quiet for a while. "
                      "Questions in the queue are still holding their credits.")

    # 3. an empty room still marked live
    if not room["viewers"] and t - room["created"] > 300 and t - last.get("empty", 0) > 900:
        last["empty"] = t
        alert(room, "Room is live with nobody watching", "empty")


def monitor_loop():
    while True:
        time.sleep(MONITOR_EVERY)
        try:
            with LOCK:
                for room in list(ROOMS.values()):
                    if room["live"]:
                        review_room(room)
        except Exception as e:                      # a monitor must never take the server down
            print("monitor error: %r" % (e,), flush=True)


def register_strike(room, user, what):
    """Someone tried to post something the filter blocked."""
    user["strikes"] += 1
    if room:
        alert(room, "%s had a message blocked (%s). Strike %d."
                    % (user["name"], what, user["strikes"]), "abuse")
    if user["strikes"] >= MUTE_AFTER_STRIKES:
        user["muted_until"] = now() + MUTE_FOR
        user["strikes"] = 0
        notify(user["uid"], "muted", "You were muted for %d minutes after repeated "
                                     "blocked messages." % int(MUTE_FOR / 60))
        if room:
            bot_say(room, "%s has been muted for %d minutes after repeated blocked "
                          "messages." % (user["name"], int(MUTE_FOR / 60)))
            alert(room, "%s auto-muted for %d min" % (user["name"], int(MUTE_FOR / 60)),
                  "mute")
        return True
    return False


def muted(user):
    left = user.get("muted_until", 0) - now()
    return int(left) if left > 0 else 0


# ------------------------------------------------------------- notifications
#
# Every user carries a short list of things that happened to them. The client
# polls it, shows a badge, and (if the person allows it) raises a desktop alert
# when the tab is in the background. In-app only: no email, no SMS, no push to
# a phone that is not looking at the page. Those need a mail service or a push
# provider, an account and a bill, and saying "notifications" without saying
# which kind is how people end up thinking a prototype can text them.

def notify(uid, kind, text, room=None):
    u = USERS.get(uid)
    if not u:
        return
    u.setdefault("notes", []).append({
        "id": nid("n_"), "at": now(), "kind": kind, "text": text,
        "room": room, "read": False})
    del u["notes"][:-40]


def notify_owners(kind, text, room=None):
    for u in USERS.values():
        if u.get("is_owner"):
            notify(u["uid"], kind, text, room)


def unread(u):
    return sum(1 for n in u.get("notes", []) if not n["read"])


def h_notes(d):
    u = USERS.get(d.get("uid"))
    if not u:
        return {"error": "unknown user"}
    return {"notes": list(reversed(u.get("notes", []))), "unread": unread(u)}


def h_notes_read(d):
    u = USERS.get(d.get("uid"))
    if not u:
        return {"error": "unknown user"}
    for n in u.get("notes", []):
        n["read"] = True
    return {"ok": True, "unread": 0}


def flag_to_host(room, user, text):
    """Tell the room's tutor, and nobody else, that someone may be struggling."""
    push(room, {"type": "flag", "private_to": room["tutor"]["uid"],
                "name": user["name"], "text": text})


def h_claim_owner(d):
    """The host proves who they are with OWNER_KEY from the environment."""
    u = USERS.get(d.get("uid"))
    if not u:
        return {"error": "unknown user"}
    if (d.get("key") or "").strip() != OWNER_KEY:
        return {"error": "That host key is not right."}
    u["is_owner"] = True
    u["can_stream"] = True
    return {"ok": True, "me": u}


def h_claim_tutor(d):
    """A vetted tutor unlocks streaming with a code the host gave them."""
    u = USERS.get(d.get("uid"))
    if not u:
        return {"error": "unknown user"}
    code = (d.get("code") or "").strip()
    if code and code in TUTOR_CODES:
        u["can_stream"] = True
        PENDING.pop(u["uid"], None)
        return {"ok": True, "me": u}
    return {"error": "That code is not valid."}


def h_request_stream(d):
    """No code? Ask the host, who sees the request in their host panel."""
    u = USERS.get(d.get("uid"))
    if not u:
        return {"error": "unknown user"}
    if u.get("can_stream"):
        return {"ok": True, "me": u}
    note = moderate((d.get("note") or "").strip()[:200])
    if note["action"] == "block":
        return {"error": "Please reword your request."}
    PENDING[u["uid"]] = {"uid": u["uid"], "name": u["name"],
                         "note": note["text"], "at": now()}
    notify_owners("request", "%s is asking to go live%s"
                  % (u["name"], (" - \"%s\"" % note["text"]) if note["text"] else ""))
    return {"ok": True, "waiting": True}


def h_decide(d):
    """Host approves or denies someone, or takes permission back."""
    owner = USERS.get(d.get("uid"))
    if not owner or not owner.get("is_owner"):
        return {"error": "Only the host can do that."}
    t = USERS.get(d.get("target"))
    if not t:
        return {"error": "no such person"}
    if d.get("approve"):
        t["can_stream"] = True
        notify(t["uid"], "approved", "You are approved to go live. The Go live "
                                     "button is unlocked.")
    else:
        was_live = t.get("can_stream")
        t["can_stream"] = False
        if was_live:
            notify(t["uid"], "revoked", "The host has taken back your permission "
                                        "to stream.")
        for rid, room in list(ROOMS.items()):      # revoking also ends their stream
            if room["tutor"]["uid"] == t["uid"] and room["live"]:
                h_end({"uid": t["uid"], "room": rid})
    PENDING.pop(t["uid"], None)
    return {"ok": True, "pending": sorted(PENDING.values(), key=lambda x: x["at"]),
            "live_tutors": live_tutors()}


def live_tutors():
    out = []
    for room in ROOMS.values():
        if room["live"]:
            out.append({"uid": room["tutor"]["uid"], "name": room["tutor"]["name"],
                        "room": room["id"], "title": room["title"]})
    return out


def h_host_state(d):
    owner = USERS.get(d.get("uid"))
    if not owner or not owner.get("is_owner"):
        return {"error": "Only the host can do that."}
    return {"pending": sorted(PENDING.values(), key=lambda x: x["at"]),
            "live_tutors": live_tutors(),
            "codes": sorted(TUTOR_CODES),
            "alerts": list(reversed(ALERTS[-12:])),
            "ai": {"on": AI_ON, "model": AI_MODEL if AI_ON else None,
                   "stats": dict(_ai_stats)}}


def h_signal(d):
    """Relay WebRTC offers/answers/ICE candidates between two people in a room."""
    room = ROOMS.get(d.get("room"))
    u = USERS.get(d.get("uid"))
    if not room or not u:
        return {"error": "bad signal"}
    push(room, {"type": "signal", "from": u["uid"], "to": d.get("to"),
                "payload": d.get("payload")})
    return {"ok": True}


SIM_NAMES = ["Maya", "Diego", "Priya", "Jonas", "Amara", "Wei", "Sofia",
             "Ibrahim", "Noor", "Tomas", "Kenji", "Lucia"]
SIM_QUESTIONS = [
    "Why does the chain rule give 2x*cos(x^2) and not cos(2x)?",
    "I keep getting the sign wrong on free body diagrams for an incline. Help?",
    "How do I know when to use a t-test vs a z-test?",
    "Can you walk through balancing C3H8 + O2 once more, slowly?",
    "Is 'because' a subordinating conjunction in this sentence? Pasting it below.",
    "My proof by induction works for n=1 but I can't do the inductive step.",
    "What's the difference between accuracy and precision for lab writeups?",
    "Stuck on q7 of the past paper: projectile with air resistance ignored.",
    "How do I factor x^3 - 8? The cube formula confuses me.",
    "Why is the derivative of ln(x) 1/x and not x^-1 * something?",
    "Can someone explain p-values like I'm twelve? Test tomorrow.",
    "Do I need a comma before 'which' here?",
]


def h_simulate(d):
    """Spawn fake students who join and ask paid questions, to demo demand."""
    room = ROOMS.get(d.get("room"))
    if not room:
        return {"error": "no such room"}
    n = max(1, min(8, int(d.get("n") or 3)))
    for _ in range(n):
        name = random.choice(SIM_NAMES) + random.choice(["", "_", str(random.randint(2, 99))])
        u = make_user(name, credits=400)
        room["viewers"][u["uid"]] = now()
        push(room, {"type": "system", "text": u["name"] + " joined"})
        if random.random() < 0.75:
            bounty = room["rate"] + random.choice([0, 0, 5, 10, 15, 25, 40])
            h_ask({"uid": u["uid"], "room": room["id"],
                   "text": random.choice(SIM_QUESTIONS), "bounty": bounty})
        else:
            h_chat({"uid": u["uid"], "room": room["id"],
                    "text": random.choice(["just here to watch, this is helpful",
                                           "wait can you redo that last step",
                                           "o7", "same question tbh", "thanks!!"])})
    return {"room": room_public(room)}


ACTIONS = {
    "signin": h_signin, "me": h_me, "rooms": h_rooms, "create": h_create,
    "join": h_join, "leave": h_leave, "chat": h_chat, "ask": h_ask,
    "boost": h_boost, "withdraw": h_withdraw, "answer": h_answer, "tip": h_tip,
    "end": h_end, "signal": h_signal, "simulate": h_simulate,
    "notes": h_notes, "notes_read": h_notes_read,
    "claim_owner": h_claim_owner, "claim_tutor": h_claim_tutor,
    "request_stream": h_request_stream, "decide": h_decide,
    "host_state": h_host_state,
}


def h_state(uid, rid, since):
    room = ROOMS.get(rid)
    if not room:
        return {"error": "no such room"}
    if uid in room["viewers"]:
        room["viewers"][uid] = now()
    evs = []
    for ev in room["events"]:
        if ev["seq"] <= since:
            continue
        if ev["type"] == "signal" and ev.get("to") not in (uid, None):
            continue
        if ev.get("private_to") and ev["private_to"] != uid:
            continue
        evs.append(ev)
    return {"seq": room["seq"], "events": evs, "room": room_public(room),
            "me": USERS.get(uid)}


# ---------------------------------------------------------------------- plumbing

class Handler(BaseHTTPRequestHandler):
    server_version = "StudyStream/0.1"
    protocol_version = "HTTP/1.1"

    def log_message(self, fmt, *args):
        if "/api/state" not in self.path:
            print("%s - %s" % (self.address_string(), fmt % args))

    def _send(self, code, body, ctype="application/json"):
        raw = body if isinstance(body, bytes) else body.encode("utf-8")
        self.send_response(code)
        self.send_header("Content-Type", ctype)
        self.send_header("Content-Length", str(len(raw)))
        self.send_header("Cache-Control", "no-store")
        self.end_headers()
        self.wfile.write(raw)

    def do_GET(self):
        u = urlparse(self.path)
        if u.path == "/api/state":
            q = parse_qs(u.query)
            with LOCK:
                out = h_state(q.get("uid", [""])[0], q.get("room", [""])[0],
                              int(q.get("since", ["0"])[0] or 0))
            return self._send(200, json.dumps(out))
        if u.path == "/api/rooms":
            with LOCK:
                out = h_rooms({})
            return self._send(200, json.dumps(out))
        # "/" is the public site, "/app" is the thing itself
        if u.path in ("/", "/index.html", "/home"):
            path = "site.html"
        elif u.path in ("/app", "/app/", "/rooms"):
            path = "app.html"
        else:
            path = u.path.lstrip("/")
        full = os.path.normpath(os.path.join(HERE, path))
        if not full.startswith(HERE) or not os.path.isfile(full):
            return self._send(404, json.dumps({"error": "not found"}))
        ctype = "text/html; charset=utf-8" if full.endswith(".html") else "text/plain"
        with open(full, "rb") as fh:
            return self._send(200, fh.read(), ctype)

    def do_POST(self):
        u = urlparse(self.path)
        if not u.path.startswith("/api/"):
            return self._send(404, json.dumps({"error": "not found"}))
        action = u.path[len("/api/"):]
        fn = ACTIONS.get(action)
        if not fn:
            return self._send(404, json.dumps({"error": "unknown action"}))
        try:
            length = int(self.headers.get("Content-Length") or 0)
            data = json.loads(self.rfile.read(length) or b"{}")
        except Exception:
            return self._send(400, json.dumps({"error": "bad json"}))
        with LOCK:
            try:
                out = fn(data if isinstance(data, dict) else {})
            except Exception as exc:                       # keep the demo alive
                out = {"error": "server error: %s" % exc}
        return self._send(200, json.dumps(out))


if __name__ == "__main__":
    # 0.0.0.0 so a host like Render can route traffic in; locally this still
    # answers on http://localhost:PORT. Render sets $PORT itself.
    # flush=True or these sit in a buffer and never reach the host's log view
    threading.Thread(target=monitor_loop, daemon=True).start()
    print("StudyStream prototype listening on port %d" % PORT, flush=True)
    print("Room monitor running: every %ds" % MONITOR_EVERY, flush=True)
    if AI_ON:
        print("Model review ON (%s), max %d messages/min" % (AI_MODEL, AI_MAX_PER_MIN), flush=True)
    else:
        print("Model review OFF: set ANTHROPIC_API_KEY to turn it on. Rules only.", flush=True)
    if TUTOR_CODES:
        print("Tutor codes active: %d" % len(TUTOR_CODES), flush=True)
    else:
        print("No TUTOR_CODES set: nobody can go live except via host approval.", flush=True)
    if OWNER_KEY_SET:
        print("Host key: taken from OWNER_KEY.", flush=True)
    else:
        print("Host key (set OWNER_KEY to keep one across restarts): %s" % OWNER_KEY, flush=True)
    ThreadingHTTPServer(("0.0.0.0", PORT), Handler).serve_forever()
