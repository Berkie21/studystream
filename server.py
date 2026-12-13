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
                  "muted_until": 0,
                  # what the platform has watched them do, vs. what they claim
                  "school": "",          # self-declared until there is a
                  "courses": [],         # database to hold a verified one
                  "verified": False,     # host ticked "credentials checked"
                  "teaches": [],         # subjects their application was approved for
                  "sessions": 0,
                  "taught_minutes": 0.0,
                  "ratings": [],
                  "approved_at": None,
                  "plan": "free",          # free | pro | plus
                  "plan_since": 0,
                  "plan_grants": [],       # term:plan keys already paid out
                  "unlocked": [],          # archive ids bought with credits
                  "tickets": []}           # event ids they hold a ticket to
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
        "course": room.get("course"),
        "school": room.get("school") or "",
        "kind": room.get("kind", "questions"),
        "doc": room.get("doc") or "",
        "rate": room["rate"],
        "price": room.get("price") or price_for(room["subject"]),
        "fee_rate": room.get("fee_rate", PLATFORM_FEE),
        "tutor": dict(room["tutor"], **record(room["tutor"]["uid"])),
        "live": room["live"],
        "viewers": len(room["viewers"]),
        "event": event_badge(room),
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
            dict({k: q[k] for k in ("id", "name", "text", "bounty", "state",
                                    "asked_at", "answered_at", "answer", "uid")},
                 rating=q.get("rating"))
            for q in room["questions"]
        ],
    }


# -------------------------------------------------------------------- pricing
#
# What a question costs is not one number. Intro algebra and graduate quantum
# are not the same work, and neither is a Tuesday in October and the week
# before finals. So the minimum bounty in a room is built from four pieces:
#
#   base      what the subject is worth at all (five tiers, below)
#   scarcity  how many approved tutors can teach it - live ones count double
#   demand    open questions per live room in that subject, right now
#   exam      one flat, small bump inside the exam windows
#
# Every piece is shown to the people paying. A price that moves without an
# explanation feels like being cheated, and this one moves on purpose.
#
# The premium belongs to the tutor, not the house. The platform's cut shrinks
# in exact proportion as the multiplier grows: 20% of the base price, always.
# A 1.5x week pays the tutor 1.5x and earns the platform the same as a quiet
# one. Scarcity pricing is meant to pull tutors toward the subjects nobody is
# covering, and it cannot do that if the platform takes the difference.

TIER_BASE = {1: 8, 2: 12, 3: 18, 4: 26, 5: 38}
TIER_NAME = {1: "intro", 2: "first-year core", 3: "upper-year",
             4: "specialised", 5: "graduate / rare"}
TIER_EG = {1: "algebra, essay help, study skills",
           2: "calculus, intro chem, Python, stats",
           3: "organic chem, linear algebra, data structures",
           4: "biochem, thermodynamics, machine learning",
           5: "quantum, actuarial exams, thesis work"}

# Keyword -> tier. Longest match wins, so "organic chemistry" beats "chemistry".
# Unknown subjects land on tier 2: the common case, and it fails cheap.
SUBJECT_TIERS = {
    "study skills": 1, "essay": 1, "writing": 1, "english": 1, "grammar": 1,
    "reading": 1, "algebra 1": 1, "geometry": 1, "trigonometry": 1,
    "pre-calc": 1, "precalculus": 1, "arithmetic": 1, "high school": 1,
    "excel": 1, "resume": 1, "spelling": 1,

    "calculus": 2, "calc 1": 2, "calc 2": 2, "statistics": 2, "stats": 2,
    "chemistry": 2, "physics": 2, "biology": 2, "economics": 2,
    "accounting": 2, "python": 2, "java": 2, "javascript": 2, "html": 2,
    "programming": 2, "psychology": 2, "sociology": 2, "business": 2,
    "french": 2, "spanish": 2, "philosophy": 2, "history": 2,

    "organic chemistry": 3, "orgo": 3, "linear algebra": 3,
    "differential equations": 3, "data structures": 3, "algorithms": 3,
    "microeconomics": 3, "macroeconomics": 3, "genetics": 3,
    "microbiology": 3, "anatomy": 3, "physiology": 3, "circuits": 3,
    "statics": 3, "dynamics": 3, "discrete math": 3, "probability": 3,
    "databases": 3, "animal science": 3, "agriculture": 3, "nutrition": 3,
    "soil science": 3, "food science": 3,

    "biochemistry": 4, "thermodynamics": 4, "fluid mechanics": 4,
    "real analysis": 4, "abstract algebra": 4, "operating systems": 4,
    "compilers": 4, "machine learning": 4, "econometrics": 4,
    "pharmacology": 4, "immunology": 4, "neuroscience": 4, "heat transfer": 4,
    "control systems": 4, "signal processing": 4, "veterinary": 4,
    "epidemiology": 4, "toxicology": 4,

    "quantum": 5, "general relativity": 5, "measure theory": 5, "topology": 5,
    "finite element": 5, "actuarial": 5, "mcat": 5, "lsat": 5, "gmat": 5,
    "thesis": 5, "dissertation": 5, "research methods": 5,
    "bioinformatics": 5, "graduate": 5,
}
_TIER_KEYS = sorted(SUBJECT_TIERS, key=len, reverse=True)

# Canadian university calendar: December and April finals, plus the shorter
# summer-semester windows. Edit these for your own school.
EXAM_WINDOWS = [((12, 1), (12, 21)), ((4, 1), (4, 26)),
                ((6, 14), (6, 25)), ((8, 8), (8, 19))]
EXAM_BUMP = 0.15          # deliberately small: exam week is when students are
                          # most stretched for money, not least
SCARCITY_TARGET = 4       # "enough" tutors for a subject; below this it climbs
SCARCITY_STEP = 0.12
SCARCITY_MAX = 1.45
DEMAND_STEP = 0.04        # per open question per live room
DEMAND_MAX = 1.20
PRICE_CAP = 2.0           # nothing ever costs more than twice its base


# A course code says more than a subject name ever did. Guelph writes them
# SUBJ*1234, and the first digit of the number is the year level - so the
# pricing tier stops being my guess about what "organic chemistry" is worth and
# becomes a fact out of the course calendar. Typed loosely on purpose:
# "chem2700", "CHEM 2700" and "chem*2700" all land on CHEM*2700.
COURSE_RE = re.compile(r"\b([A-Za-z]{2,5})\s*[*\- ]?\s*(\d{4})\b")

# year level -> price tier. 1000-level is first-year core, not remedial.
LEVEL_TIER = {0: 2, 1: 2, 2: 3, 3: 4, 4: 4, 5: 5, 6: 5, 7: 5, 8: 5, 9: 5}


def parse_course(text):
    """-> {'code','subj','number','level'} or None. Nothing is rejected for
    not being a course: the open layer still takes 'Essay help'."""
    m = COURSE_RE.search(text or "")
    if not m:
        return None
    subj, num = m.group(1).upper(), m.group(2)
    return {"code": "%s*%s" % (subj, num), "subj": subj,
            "number": int(num), "level": int(num[0])}


# Schools are a plain list, not a hard-coded Guelph. Adding Western is adding
# a line here, which is the whole expansion story.
SCHOOLS = {
    "uoguelph.ca": "University of Guelph",
    "uwo.ca": "Western University",
    "uwaterloo.ca": "University of Waterloo",
    "mcmaster.ca": "McMaster University",
    "utoronto.ca": "University of Toronto",
    "queensu.ca": "Queen's University",
    "torontomu.ca": "Toronto Metropolitan University",
    "yorku.ca": "York University",
}
DEFAULT_SCHOOL = os.environ.get("DEFAULT_SCHOOL", "University of Guelph")


def clean_school(name):
    name = str(name or "").strip()[:60]
    if not name:
        return ""
    low = name.lower()
    for dom, full in SCHOOLS.items():          # someone types the domain
        if low == dom or low == full.lower():
            return full
    m = moderate(name)
    return "" if m["action"] == "block" else m["text"]


def clean_courses(raw):
    out = []
    if isinstance(raw, str):          # a comma-separated string is fine too
        raw = raw.split(",")
    for c in (raw or [])[:12]:
        got = parse_course(str(c))
        if got and got["code"] not in out:
            out.append(got["code"])
    return out


def h_set_school(d):
    """Self-declared, and labelled self-declared everywhere it shows. Email
    verification turns this into a badge once there is a database to keep it
    in - a verification that dies on restart is worse than none."""
    u = USERS.get(d.get("uid"))
    if not u:
        return {"error": "unknown user"}
    if "school" in d:
        u["school"] = clean_school(d.get("school"))
    if "courses" in d:
        u["courses"] = clean_courses(d.get("courses"))
    return {"ok": True, "me": u}


def subject_key(subject):
    s = (subject or "").lower()
    for kw in _TIER_KEYS:
        if kw in s:
            return kw, SUBJECT_TIERS[kw]
    return (s.strip() or "general"), 2


def exam_now(when=None):
    t = time.localtime(when if when else now())
    md = (t.tm_mon, t.tm_mday)
    for a, b in EXAM_WINDOWS:
        if a <= md <= b:
            return True
    return False


def course_key(text):
    """The key something is counted under: its course code if it has one."""
    c = parse_course(text)
    return c["code"].lower() if c else subject_key(text)[0]


def room_key(r):
    return (r["course"] or "").lower() if r.get("course") else course_key(r["subject"])


def subject_supply(key, as_tutor=None):
    """Who can teach this right now. Live tutors count double - a name on an
    approved list is a maybe, a person already on camera is a yes.

    as_tutor is the person about to open a room in this subject: they count as
    live, and are not also counted as merely approved. Without that, pricing a
    room as it is created would ignore its own tutor, and the floor would jump
    rather than fall when somebody new showed up to teach."""
    live = 1 if as_tutor else 0
    open_q = 0
    for r in ROOMS.values():
        if r["live"] and room_key(r) == key:
            live += 1
            open_q += len([q for q in r["questions"] if q["state"] == "open"])
    approved = 0
    for u in USERS.values():
        if u["uid"] == as_tutor:
            continue
        if u.get("can_stream") and any(course_key(s) == key
                                       for s in (u.get("teaches") or [])):
            approved += 1
    return live, approved, open_q


def price_for(subject, as_tutor=None):
    course = parse_course(subject)
    if course:
        # a course code is exact; the keyword guess is only the fallback
        key, tier = course["code"].lower(), LEVEL_TIER.get(course["level"], 3)
    else:
        key, tier = subject_key(subject)
    base = TIER_BASE[tier]
    live, approved, open_q = subject_supply(key, as_tutor)
    supply = live * 2 + approved

    scarcity = min(SCARCITY_MAX,
                   1.0 + SCARCITY_STEP * max(0, SCARCITY_TARGET - supply))
    demand = min(DEMAND_MAX, 1.0 + DEMAND_STEP * (open_q / float(live))) \
        if live else 1.0
    exam = exam_now()
    mult = min(PRICE_CAP, scarcity * demand * (1.0 + (EXAM_BUMP if exam else 0.0)))
    floor = max(1, int(round(base * mult)))

    # 20% of the base, never 20% of the premium
    fee_rate = PLATFORM_FEE * (base / float(floor))

    bits = ["%d cr base (%s)" % (base, TIER_NAME[tier])]
    if course:
        bits[0] += " - %s is a %d000-level course" % (course["code"], course["level"])
    if scarcity > 1.001:
        bits.append("x%.2f scarcity (%d live, %d approved)"
                    % (scarcity, live, approved))
    if demand > 1.001:
        bits.append("x%.2f demand (%d open)" % (demand, open_q))
    if exam:
        bits.append("x%.2f exam period" % (1.0 + EXAM_BUMP))
    return {"subject": (subject or "").strip(),
            "course": course["code"] if course else None,
            "key": key, "tier": tier,
            "tier_name": TIER_NAME[tier], "base": base, "min": floor,
            "scarcity": round(scarcity, 2), "demand": round(demand, 2),
            "exam": exam, "mult": round(mult, 2),
            "live": live, "approved": approved, "open": open_q,
            "fee_rate": round(fee_rate, 4),
            "fee_pct": int(round(fee_rate * 100)),
            "why": " ".join(bits)}


def h_pricing(d):
    # as_tutor only when the asker is somebody allowed to teach it: the number
    # a tutor sees on the Go live form has to match the one they will get.
    u = USERS.get(d.get("uid"))
    as_tutor = u["uid"] if (u and u.get("can_stream") and d.get("as_tutor")) else None
    return {"price": price_for(d.get("subject") or "", as_tutor),
            "exam": exam_now(),
            "card": [{"tier": t, "name": TIER_NAME[t], "base": TIER_BASE[t],
                      "eg": TIER_EG[t]} for t in sorted(TIER_BASE)]}


# --------------------------------------------------------------- applications
#
# Reviews are the usual trust signal, and a new platform has none of them: the
# first tutor to go live has taught nobody, so there is nothing for a student
# to go on. Credentials fill that gap. Someone applies, says what they have
# taught and what they studied, and the host approves or declines. What they
# submitted then shows on their room card and profile, next to whatever track
# record the platform itself has watched them build.
#
# The two are kept apart on purpose:
#   claimed    what the tutor says - their degree, their TA work, their hours
#   verified   the host saw evidence and ticked the box
#   measured   what this server counted itself: sessions, minutes, answers,
#              and the ratings students left afterwards
#
# Claimed is free to type, so it is labelled claimed everywhere it appears.
# Nothing here is a background check, and the UI says so.

APPS = {}                 # uid -> application

CRED_KINDS = {"degree": "Degree or program", "course": "Course grade",
              "ta": "TA or lab demonstrator", "job": "Tutoring or teaching job",
              "cert": "Certificate or training", "award": "Award",
              "other": "Other"}


def clean_creds(raw):
    out = []
    for c in (raw or [])[:10]:
        if not isinstance(c, dict):
            continue
        kind = c.get("kind") if c.get("kind") in CRED_KINDS else "other"
        title = moderate(str(c.get("title") or "").strip()[:90])
        org = moderate(str(c.get("org") or "").strip()[:70])
        detail = moderate(str(c.get("detail") or "").strip()[:200])
        if "block" in (title["action"], org["action"], detail["action"]):
            continue
        if not title["text"]:
            continue
        year = str(c.get("year") or "").strip()[:9]
        out.append({"kind": kind, "kind_name": CRED_KINDS[kind],
                    "title": title["text"], "org": org["text"],
                    "year": year, "detail": detail["text"]})
    return out


def clean_links(raw):
    out = []
    for s in (raw or [])[:4]:
        s = str(s or "").strip()[:200]
        if s.startswith("http://") or s.startswith("https://"):
            out.append(s)
    return out


def h_apply(d):
    """Apply to teach. Replaces any earlier application from the same person."""
    u = USERS.get(d.get("uid"))
    if not u:
        return {"error": "unknown user"}
    teaches = [str(s).strip()[:40] for s in (d.get("teaches") or []) if str(s).strip()]
    teaches = teaches[:6]
    if not teaches:
        return {"error": "List at least one subject you would teach."}
    school = moderate(str(d.get("school") or "").strip()[:80])
    program = moderate(str(d.get("program") or "").strip()[:80])
    pitch = moderate(str(d.get("pitch") or "").strip()[:600])
    resume = moderate(str(d.get("resume") or "").strip()[:4000])
    if "block" in (school["action"], program["action"], pitch["action"],
                   resume["action"]):
        return {"error": "Please reword your application."}
    if not school["text"]:
        return {"error": "Say where you study or studied."}
    creds = clean_creds(d.get("creds"))
    if not creds and not resume["text"]:
        return {"error": "Add at least one credential, or paste a resume."}
    try:
        hours = max(0, min(20000, int(d.get("hours") or 0)))
    except (TypeError, ValueError):
        hours = 0
    bad = [s for s in teaches if moderate(s)["action"] == "block"]
    if bad:
        return {"error": "Please reword your subjects."}
    app = {"uid": u["uid"], "name": u["name"], "at": now(),
           "school": school["text"], "program": program["text"],
           "year": str(d.get("year") or "").strip()[:20],
           "teaches": teaches, "hours": hours, "pitch": pitch["text"],
           "resume": resume["text"], "links": clean_links(d.get("links")),
           "creds": creds, "state": "pending", "decided_at": None,
           "verified": False, "note": ""}
    APPS[u["uid"]] = app
    PENDING.pop(u["uid"], None)       # the application supersedes a bare request
    notify_owners("application",
                  "%s applied to teach %s - %d credential(s), %d claimed hours"
                  % (u["name"], ", ".join(teaches), len(creds), hours))
    notify(u["uid"], "applied",
           "Your application is in. The host sees it in their panel.")
    return {"ok": True, "app": app}


def h_my_app(d):
    u = USERS.get(d.get("uid"))
    if not u:
        return {"error": "unknown user"}
    return {"app": APPS.get(u["uid"]), "kinds": CRED_KINDS}


def h_app_decide(d):
    """Host approves or declines an application, and says whether the
    credentials were actually checked."""
    owner = USERS.get(d.get("uid"))
    if not owner or not owner.get("is_owner"):
        return {"error": "Only the host can do that."}
    app = APPS.get(d.get("target"))
    t = USERS.get(d.get("target"))
    if not app or not t:
        return {"error": "no such application"}
    note = moderate(str(d.get("note") or "").strip()[:200])
    app["note"] = "" if note["action"] == "block" else note["text"]
    app["decided_at"] = now()
    if d.get("approve"):
        app["state"] = "approved"
        app["verified"] = bool(d.get("verified"))
        t["can_stream"] = True
        t["teaches"] = list(app["teaches"])
        t["verified"] = app["verified"]
        t["approved_at"] = now()
        notify(t["uid"], "approved",
               "You are approved to teach %s.%s The Go live button is unlocked."
               % (", ".join(app["teaches"]),
                  " Your credentials are marked verified." if app["verified"]
                  else " Credentials are shown as claimed, not verified."))
    else:
        app["state"] = "declined"
        app["verified"] = False
        t["can_stream"] = False
        t["verified"] = False
        notify(t["uid"], "declined",
               "Your application was not approved."
               + ((" Host's note: " + app["note"]) if app["note"] else ""))
        for rid, room in list(ROOMS.items()):
            if room["tutor"]["uid"] == t["uid"] and room["live"]:
                h_end({"uid": t["uid"], "room": rid})
    return {"ok": True, "app": app}


def record(uid):
    """What the platform itself has watched this tutor do. Nothing claimed."""
    u = USERS.get(uid) or {}
    app = APPS.get(uid) or {}
    rs = u.get("ratings") or []
    return {"verified": bool(u.get("verified")),
            "approved": bool(u.get("can_stream")),
            "sessions": u.get("sessions", 0),
            "minutes": int(u.get("taught_minutes", 0)),
            "answered": u.get("answered", 0),
            "rating": round(sum(rs) / float(len(rs)), 2) if rs else None,
            "rating_n": len(rs),
            "creds": len(app.get("creds") or []),
            "claimed_hours": app.get("hours", 0),
            "teaches": list(u.get("teaches") or app.get("teaches") or [])}


def h_profile(d):
    """Public tutor profile. Only ever shown for an approved tutor: an
    application that was never approved is not public information."""
    uid = d.get("target")
    u = USERS.get(uid)
    if not u:
        return {"error": "no such tutor"}
    app = APPS.get(uid)
    if not u.get("can_stream"):
        return {"error": "That person is not an approved tutor."}
    out = {"uid": uid, "name": u["name"], "record": record(uid)}
    if app and app.get("state") == "approved":
        out["app"] = {"school": app["school"], "program": app["program"],
                      "year": app["year"], "teaches": app["teaches"],
                      "hours": app["hours"], "pitch": app["pitch"],
                      "creds": app["creds"], "links": app["links"],
                      "resume": app["resume"], "verified": app["verified"],
                      "since": app.get("decided_at")}
    return out


def h_rate(d):
    """A student rates an answer they paid for. One rating per question."""
    room = ROOMS.get(d.get("room"))
    u = USERS.get(d.get("uid"))
    if not room or not u:
        return {"error": "bad rating"}
    try:
        stars = int(d.get("stars") or 0)
    except (TypeError, ValueError):
        return {"error": "bad rating"}
    if stars < 1 or stars > 5:
        return {"error": "rate 1 to 5"}
    for q in room["questions"]:
        if q["id"] == d.get("qid"):
            if q["uid"] != u["uid"]:
                return {"error": "not your question"}
            if q["state"] != "answered":
                return {"error": "not answered yet"}
            if q.get("rating"):
                return {"error": "already rated"}
            q["rating"] = stars
            t = USERS.get(room["tutor"]["uid"])
            if t is not None:
                t.setdefault("ratings", []).append(stars)
                notify(t["uid"], "rating",
                       "%s rated your answer %d/5 in %s"
                       % (u["name"], stars, room["title"]), room["id"])
            push(room, {"type": "rated", "qid": q["id"], "stars": stars})
            return {"ok": True}
    return {"error": "no such question"}


# ------------------------------------------------------------------- survey
#
# Validation, not applause. Every question here is about what somebody would
# actually do - what they did last time they were stuck, what they would pay,
# whether they would turn up and teach - because "is this a good idea" gets a
# polite yes from everybody and tells you nothing.
#
# Answers live in memory with everything else, so they die on a restart. Pull
# the CSV before you close the laptop: /api/survey.csv?uid=<your host uid>.

SURVEYS = []
SURVEY_MAX = 5000          # a cap, so a bot with a loop cannot eat the memory

SURVEY_ROLES = {"student": "Student", "tutor": "Tutor, TA or peer helper",
                "teacher": "Teacher or professor", "work": "Working / industry",
                "other": "Other"}
SURVEY_PAY = {"no": "I would not pay", "1": "Up to $1", "3": "$2 to $3",
              "5": "$5 or more", "unsure": "Not sure"}
SURVEY_TEACH = {"yes": "Yes", "maybe": "Maybe", "no": "No", "na": "Not for me"}


def h_survey(d):
    if len(SURVEYS) >= SURVEY_MAX:
        return {"error": "The survey is closed for now. Thank you."}
    role = d.get("role") if d.get("role") in SURVEY_ROLES else "other"
    pay = d.get("pay") if d.get("pay") in SURVEY_PAY else "unsure"
    teach = d.get("teach") if d.get("teach") in SURVEY_TEACH else "na"
    stuck = moderate(str(d.get("stuck") or "").strip()[:500])
    blocker = moderate(str(d.get("blocker") or "").strip()[:500])
    if "block" in (stuck["action"], blocker["action"]):
        return {"error": "Please reword your answer."}
    email = str(d.get("email") or "").strip()[:120]
    if email and ("@" not in email or " " in email):
        return {"error": "That email address does not look right."}
    SURVEYS.append({"at": now(), "role": role, "pay": pay, "teach": teach,
                    "stuck": stuck["text"], "blocker": blocker["text"],
                    "email": email, "subject": str(d.get("subject") or "").strip()[:60]})
    notify_owners("survey", "A survey answer came in (%d in total)" % len(SURVEYS))
    return {"ok": True, "count": len(SURVEYS)}


def survey_summary():
    def tally(key, table):
        out = {k: 0 for k in table}
        for s in SURVEYS:
            out[s[key]] = out.get(s[key], 0) + 1
        return out
    # the number that matters: how many said they would pay anything at all
    would_pay = len([s for s in SURVEYS if s["pay"] in ("1", "3", "5")])
    return {"count": len(SURVEYS),
            "would_pay": would_pay,
            "would_teach": len([s for s in SURVEYS if s["teach"] == "yes"]),
            "emails": len([s for s in SURVEYS if s["email"]]),
            "roles": tally("role", SURVEY_ROLES),
            "pay": tally("pay", SURVEY_PAY),
            # labels, not codes: the host panel should read like English
            "recent": [dict(r, role=SURVEY_ROLES.get(r["role"], r["role"]),
                            pay=SURVEY_PAY.get(r["pay"], r["pay"]),
                            teach=SURVEY_TEACH.get(r["teach"], r["teach"]))
                       for r in reversed(SURVEYS[-25:])]}


def h_survey_results(d):
    owner = USERS.get(d.get("uid"))
    if not owner or not owner.get("is_owner"):
        return {"error": "Only the host can do that."}
    return survey_summary()


def survey_csv():
    rows = ["at,role,would_pay,would_teach,subject,stuck,blocker,email"]
    def q(v):
        return '"' + str(v).replace('"', '""').replace("\n", " ") + '"'
    for s in SURVEYS:
        rows.append(",".join(q(x) for x in [
            time.strftime("%Y-%m-%d %H:%M", time.localtime(s["at"])),
            SURVEY_ROLES.get(s["role"], s["role"]),
            SURVEY_PAY.get(s["pay"], s["pay"]),
            SURVEY_TEACH.get(s["teach"], s["teach"]),
            s["subject"], s["stuck"], s["blocker"], s["email"]]))
    return "\n".join(rows) + "\n"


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
    # a course code may be typed in its own field or buried in the subject
    course = parse_course(d.get("course") or "") or parse_course(d.get("subject") or "")
    # The two session types the TAs described, and they are not cosmetic:
    #   walkthrough - planned, a past exam or problem set, follow-along doc
    #   questions   - blank page, the queue decides what gets explained
    kind = d.get("kind") if d.get("kind") in ("walkthrough", "questions") else "questions"
    doc = str(d.get("doc") or "").strip()[:300]
    if doc and not (doc.startswith("http://") or doc.startswith("https://")):
        doc = ""
    price = price_for(course["code"] if course else (d.get("subject") or "General"),
                      u["uid"])
    try:
        asked_rate = int(d.get("rate") or 0)
    except (TypeError, ValueError):
        asked_rate = 0
    # The tutor may charge above the floor, never below it. The floor and the
    # platform's cut are frozen at this moment so they cannot move under the
    # feet of someone already in the room.
    rate = max(price["min"], min(500, asked_rate))
    rid = nid("r_")
    ROOMS[rid] = {
        "id": rid,
        "title": (d.get("title") or "Study session").strip()[:80],
        "subject": (d.get("subject") or "General").strip()[:40],
        "course": course["code"] if course else None,
        "school": u.get("school") or "",
        "kind": kind,
        "doc": doc,
        "rate": rate,
        "price": price,
        "fee_rate": price["fee_rate"],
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
    announce(ROOMS[rid])
    return {"room": room_public(ROOMS[rid])}


def announce(room):
    """"Your TA for CHEM*1040 just went live" is a notification somebody wants
    at 9pm in December. "A tutor went live" is not."""
    key = room_key(room)
    who = room["tutor"]["uid"]
    for u in USERS.values():
        if u["uid"] == who:
            continue
        if any(course_key(c) == key for c in (u.get("courses") or [])):
            notify(u["uid"], "live", "%s went live in %s - %s"
                   % (room["tutor"]["name"], room.get("course") or room["subject"],
                      room["title"]), room["id"])


def h_join(d):
    room = ROOMS.get(d.get("room"))
    u = USERS.get(d.get("uid"))
    if not room or not u:
        return {"error": "no such room"}
    gate = door_check(room, u)
    if gate:
        return gate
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
    floor = question_floor(u, room)
    if bounty < floor:
        price = room.get("price") or {}
        extra = ""
        if floor < room["rate"]:
            extra = " - %d for you, %d%% off on %s" % (
                floor, int(round(plan_of(u)["ask_off"] * 100)), plan_of(u)["name"])
        return {"error": "minimum in this room is %d credits (%s)%s"
                         % (room["rate"], price.get("why", "set by the tutor"), extra)}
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
            fee = int(round(q["bounty"] * room.get("fee_rate", PLATFORM_FEE)))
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
    fee = int(round(amount * room.get("fee_rate", PLATFORM_FEE)))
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
    tutor = USERS.get(room["tutor"]["uid"])
    if tutor is not None:
        tutor["sessions"] = tutor.get("sessions", 0) + 1
        tutor["taught_minutes"] = round(
            tutor.get("taught_minutes", 0.0) + (now() - room["created"]) / 60.0, 1)
    entry = archive_room(room)
    door = settle_event(room)
    push(room, {"type": "ended", "text": "Stream ended"})
    return {"ok": True, "archived": bool(entry), "door": door,
            "archive_term": term_public() if entry else None}


# -------------------------------------------------------------- what a credit is
#
# Credits are the prototype's money, and this is the only exchange rate in the
# file. It exists so that a $5 door and a 20-credit question can appear on the
# same screen without either of them lying about the other.

CREDIT_CENTS = 10                 # one credit is ten cents


def dollars(credits):
    return "$%.2f" % (credits * CREDIT_CENTS / 100.0)


# ------------------------------------------------------------------- plans
#
# Three tiers, and they are spaced on four axes rather than one, because a
# single axis makes the middle tier look like a tax:
#
#   the archive   Free sees that a session happened. Both paid tiers can play
#                 back any of them, any course, any school.
#   credits       the monthly allowance, which is most of what Free is missing
#   discounts     paid tiers ask questions and unlock notes for less
#   the door      exam-week events cost $5 to get into. Pro pays $3.
#                 Pro Plus walks in.
#
# That last line is the whole shape of the ladder. Pro is the everyday tier:
# replays and a credit float. Pro Plus is the one that pays for itself in the
# week anybody actually needs it - two events in December is $10 of door, and
# the step up from Pro costs $7.
#
# What a subscription deliberately does NOT buy is a better place in a live
# queue. The queue is paid for question by question by the people in the room,
# and a subscriber jumping it would be taking something those people bought.

PLANS = {
    "free": {
        "id": "free", "name": "Free", "price": 0,
        "line": "Watch live, pay per question",
        "archive": "none", "credits": 0,
        "ask_off": 0.0, "notes_off": 0.0, "door": 50,
        "value": "Costs nothing and always will",
        "perks": ["Watch any ordinary room live",
                  "Ask questions at the room's price",
                  "See what is in the archive, but not play it",
                  "$5 at the door for exam-week events"],
    },
    "pro": {
        "id": "pro", "name": "Pro", "price": 7,
        "line": "The whole archive, and cheaper questions",
        "archive": "all", "credits": 50,
        "ask_off": 0.10, "notes_off": 0.25, "door": 30,
        "value": "Pays for itself at three questions a month",
        "perks": ["Everything in Free",
                  "Replays of every archived session, any course, any school",
                  "50 credits a month, about three questions",
                  "10% off every question you ask",
                  "25% off unlocking a session's written notes",
                  "$3 at the door instead of $5",
                  "Go-live alerts for the courses you are taking"],
    },
    "plus": {
        "id": "plus", "name": "Pro Plus", "price": 14,
        "line": "Every event, no door, every exam week",
        "archive": "all", "credits": 110,
        "ask_off": 0.25, "notes_off": 0.50, "door": 0,
        "value": "Two events in a week and it has already paid for itself",
        "perks": ["Everything in Pro",
                  "Walk into every exam-week event, no door charge",
                  "110 credits a month, about six questions",
                  "25% off every question you ask",
                  "50% off unlocking written notes",
                  "The event calendar before anybody else sees it"],
    },
}
PLAN_ORDER = ["free", "pro", "plus"]


def plan_of(u):
    return PLANS.get((u or {}).get("plan") or "free", PLANS["free"])


def question_floor(u, room):
    """What this person has to pay to ask here. The room's floor is the same
    for everybody; a subscription takes a slice off what the asker hands over,
    and the platform - not the tutor - wears the difference."""
    off = plan_of(u)["ask_off"]
    return max(1, int(round(room["rate"] * (1.0 - off))))


def unlock_price_for(u, entry):
    off = plan_of(u)["notes_off"]
    return max(1, int(round((entry.get("unlock_price") or 5) * (1.0 - off))))


def door_price(u):
    """What getting into a ticketed event costs this person, in credits."""
    return plan_of(u)["door"]


def h_plans(d):
    u = USERS.get(d.get("uid"))
    return {"plans": [PLANS[k] for k in PLAN_ORDER],
            "plan": (u or {}).get("plan") or "free",
            "term": term_public()}


def h_subscribe(d):
    """Pick a plan. No money changes hands anywhere in this prototype."""
    u = USERS.get(d.get("uid"))
    want = (d.get("plan") or "").strip().lower()
    if not u:
        return {"error": "sign in first"}
    if want not in PLANS:
        return {"error": "no such plan"}
    was = u.get("plan") or "free"
    u["plan"] = want
    u["plan_since"] = now()
    # The monthly credits land once per plan per term, so flipping the plan
    # back and forth is not a way to print credits.
    grant_key = "%s:%s" % (term_of(), want)
    grants = u.setdefault("plan_grants", [])
    given = 0
    if want != "free" and grant_key not in grants:
        grants.append(grant_key)
        given = PLANS[want]["credits"]
        u["credits"] += given
    if want != was:
        notify(u["uid"], "plan",
               "You are on %s. %s" % (PLANS[want]["name"], PLANS[want]["line"]))
    return {"ok": True, "me": u, "granted": given, "plan": PLANS[want]}


# ----------------------------------------------------------------- semesters
#
# The archive is wiped every semester, on purpose, and it is the one rule here
# that is a product decision rather than a technical one:
#
#   - a course changes between terms, so last year's walkthrough of "the final"
#     is a different final, and a confident wrong answer is worse than none;
#   - it keeps the thing a reason to turn up live, instead of a library that
#     slowly replaces the people;
#   - an answer somebody paid for stops following them around forever.
#
# Guelph runs three: Winter (January to April), Summer (May to August) and
# Fall (September to December).

TERM_NAMES = {"W": "Winter", "S": "Summer", "F": "Fall"}


def term_of(when=None):
    t = time.localtime(when if when is not None else now())
    code = "W" if t.tm_mon <= 4 else ("S" if t.tm_mon <= 8 else "F")
    return "%s%d" % (code, t.tm_year)


def term_label(term):
    return "%s %s" % (TERM_NAMES.get(term[:1], "Term"), term[1:])


def term_ends(term):
    """Midnight on the first day of the term after this one."""
    code, year = term[:1], int(term[1:])
    nxt = {"W": (5, year), "S": (9, year), "F": (1, year + 1)}[code]
    return time.mktime((nxt[1], nxt[0], 1, 0, 0, 0, 0, 1, -1))


def term_public():
    t = term_of()
    ends = term_ends(t)
    return {"term": t, "label": term_label(t), "ends": ends,
            "days_left": max(0, int((ends - now()) / 86400.0)),
            "wipes_on": time.strftime("%d %B %Y", time.localtime(ends))}


# ------------------------------------------------------------------- archive

ARCHIVE = {}              # aid -> an ended session, until the term turns over
ARCHIVE_MAX = 2000


def archive_room(room):
    """Keep what was asked and what was answered. Not who asked it."""
    answered = [q for q in room["questions"] if q["state"] == "answered"]
    if not answered:
        return None       # a session nobody asked anything in archives nothing
    aid = nid("a_")
    # What it costs to unlock the written record afterwards: half of one
    # question in this room, never less than 5 credits. It is priced off the
    # room because a fourth-year course is harder to write up than algebra.
    unlock = max(5, int(round(room["rate"] * 0.5)))
    ARCHIVE[aid] = {
        "id": aid, "title": room["title"], "subject": room["subject"],
        "unlock_price": unlock,
        # Nothing is recorded yet - see can_watch and the README. The flag is
        # here so the gate is real the day a recorder exists.
        "video": False,
        "course": room.get("course"), "school": room.get("school") or "",
        "kind": room.get("kind", "questions"), "doc": room.get("doc") or "",
        "tutor": {"uid": room["tutor"]["uid"], "name": room["tutor"]["name"]},
        "ended": now(), "term": term_of(),
        "minutes": round((now() - room["created"]) / 60.0, 1),
        # No asker name and no uid: the question is kept, the questioner is not.
        "answers": [{"q": q["text"], "a": q["answer"] or "",
                     "bounty": q["bounty"]} for q in answered],
    }
    if len(ARCHIVE) > ARCHIVE_MAX:
        for old in sorted(ARCHIVE.values(), key=lambda e: e["ended"])[:50]:
            ARCHIVE.pop(old["id"], None)
    return ARCHIVE[aid]


def sweep_archive():
    """Drop everything that belongs to a term that has ended."""
    this_term = term_of()
    gone = [a for a in ARCHIVE.values() if a["term"] != this_term]
    for a in gone:
        ARCHIVE.pop(a["id"], None)
    return len(gone)


# Two different things live in an archived session, and they are sold two
# different ways:
#
#   the replay   - watching it back is what a subscription buys. Pro covers the
#                  courses you are in, Pro Plus covers every course.
#   the notes    - the written question-and-answer record. That costs credits,
#                  per session, subscription or not, and the tutor who wrote
#                  those answers is paid again when somebody unlocks them.
#
# Keeping them apart means a subscription is a flat, predictable thing, while
# the writing stays something a tutor earns from more than once.

def can_watch(u, entry):
    """The replay. Free sees it exists, Pro gets its own courses, Plus all."""
    reach = plan_of(u)["archive"]
    if reach == "all":
        return True
    if reach == "none":
        return False
    mine = {course_key(c) for c in (u or {}).get("courses") or []}
    key = course_key(entry.get("course") or entry.get("subject") or "")
    return bool(key and key in mine)


def has_notes(u, entry):
    """The written record: bought per session, with credits."""
    return bool(u) and entry["id"] in (u.get("unlocked") or [])


def h_unlock(d):
    """Pay credits for one session's written questions and answers."""
    u = USERS.get(d.get("uid"))
    a = ARCHIVE.get(d.get("id"))
    if not u or not a:
        return {"error": "no such session"}
    if has_notes(u, a):
        return {"ok": True, "me": u, "already": True}
    full = a.get("unlock_price") or 5
    price = unlock_price_for(u, a)
    if u["credits"] < price:
        return {"error": "that costs %d credits and you have %d"
                         % (price, u["credits"])}
    u["credits"] -= price
    u["spent"] = u.get("spent", 0) + price
    u.setdefault("unlocked", []).append(a["id"])
    # The tutor wrote these answers; they get paid for them again, on the same
    # split as a live bounty - and on the FULL price, not the discounted one.
    # A Pro Plus reader pays half; the tutor is not the one giving up the half.
    price = full
    fee = int(round(price * PLATFORM_FEE))
    tutor = USERS.get(a["tutor"]["uid"])
    if tutor is not None:
        tutor["credits"] += price - fee
        tutor["earned"] += price - fee
        notify(tutor["uid"], "unlock",
               "Someone unlocked your notes from %s (+%d cr)"
               % (a["title"], price - fee))
    return {"ok": True, "me": u, "paid": unlock_price_for(u, a),
            "list_price": full, "answers": a["answers"]}


def h_archive(d):
    u = USERS.get(d.get("uid"))
    sweep_archive()
    want = (d.get("q") or "").strip().lower()
    out = []
    for a in sorted(ARCHIVE.values(), key=lambda e: -e["ended"]):
        hay = " ".join([a["title"], a.get("course") or "", a["subject"],
                        a.get("school") or ""]).lower()
        if want and want not in hay:
            continue
        row = {k: a[k] for k in ("id", "title", "subject", "course", "school",
                                 "kind", "doc", "tutor", "ended", "minutes",
                                 "term", "unlock_price", "video")}
        row["questions"] = len(a["answers"])
        row["your_price"] = unlock_price_for(u, a)
        row["can_watch"] = can_watch(u, a)
        row["notes"] = has_notes(u, a)
        row["answers"] = a["answers"] if row["notes"] else []
        out.append(row)
    return {"archive": out, "term": term_public(),
            "plan": (u or {}).get("plan") or "free",
            "plans": [PLANS[k] for k in PLAN_ORDER]}


# -------------------------------------------------------------------- events
#
# Ordinary nights are free to watch. The week before a midterm is not.
#
# An EVENT is a session with a door: a tutor announces that they will be live
# at a particular hour for a particular course, and the people who want in buy
# a ticket beforehand. The money sits in escrow exactly like a question bounty
# and is only released once the session has actually happened. If the tutor
# never shows up, every ticket is refunded without anybody having to ask.
#
# Nothing here puts a tutor on a shift. An event is an offer, not a rota: they
# post it, the room fills or it does not, and if they go live they take the
# door plus whatever the queue pays them on top. That is the entire supply
# argument. A hundred people at $5 the night before a chemistry midterm is a
# reason to clear your evening in a way that three questions at 20 credits is
# not, and the hundredth ticket costs the tutor nothing to serve.
#
# The scarcity is the point as well. Miss it and it is gone - the archive is
# a separate purchase and it is wiped at the end of term anyway.

EVENTS = {}
EVENT_MAX_AHEAD = 21 * 86400      # no selling tickets to next semester
EVENT_MIN_AHEAD = 5 * 60          # five minutes' notice, minimum
EVENT_GRACE = 45 * 60             # a no-show after this refunds everybody
REMIND_AT = (3600, 1200, 300)     # an hour, twenty minutes, five minutes out
DOOR_TO_TUTOR = 30                # what a Pro Plus walk-in is worth to the tutor


def door_value(u):
    """What a head through the door is worth to the tutor. A Pro Plus member
    pays nothing at the door, and the tutor is still paid for them - out of
    subscription money, because the tutor did not offer that discount."""
    paid = door_price(u)
    return paid if paid else DOOR_TO_TUTOR


def event_of(room):
    return EVENTS.get(room.get("event") or "") if room else None


def has_ticket(ev, u):
    return bool(u) and u["uid"] in (ev or {}).get("tickets", {})


def event_public(ev, u=None):
    starts_in = int(ev["starts"] - now())
    return {
        "id": ev["id"], "title": ev["title"], "subject": ev["subject"],
        "course": ev.get("course"), "school": ev.get("school") or "",
        "kind": ev.get("kind", "questions"), "doc": ev.get("doc") or "",
        "tutor": dict(ev["tutor"], **record(ev["tutor"]["uid"])),
        "starts": ev["starts"], "starts_in": starts_in,
        "minutes": ev["minutes"], "rate": ev["rate"],
        "state": ev["state"], "room": ev.get("room"),
        "sold": len(ev["tickets"]),
        "pot": ev["gross"],
        "door": DOOR_BASE,
        "door_text": dollars(DOOR_BASE),
        "your_door": door_price(u),
        "your_door_text": "included" if u and not door_price(u) else dollars(door_price(u)),
        "ticket": has_ticket(ev, u),
        "mine": bool(u) and u["uid"] == ev["tutor"]["uid"],
        "term": ev["term"],
    }


DOOR_BASE = 50                    # 50 credits, which is $5.00


def h_schedule(d):
    """A tutor announces an event. Nothing is charged to anybody yet."""
    u = USERS.get(d.get("uid"))
    if not u:
        return {"error": "sign in first"}
    if not u.get("can_stream"):
        return {"error": "You need the host's permission before you can put an "
                         "event on the calendar."}
    title = moderate(d.get("title") or "Exam review")
    subject = moderate(d.get("subject") or "General")
    if "block" in (title["action"], subject["action"]):
        return {"error": "Please reword the event title."}
    course = parse_course(d.get("course") or "") or parse_course(d.get("subject") or "")
    kind = d.get("kind") if d.get("kind") in ("walkthrough", "questions") else "walkthrough"
    doc = str(d.get("doc") or "").strip()[:300]
    if doc and not (doc.startswith("http://") or doc.startswith("https://")):
        doc = ""
    try:
        starts = float(d.get("starts") or 0)
    except (TypeError, ValueError):
        return {"error": "bad start time"}
    if starts < now() + EVENT_MIN_AHEAD:
        return {"error": "An event needs at least five minutes' notice, so "
                         "people have time to see it."}
    if starts > now() + EVENT_MAX_AHEAD:
        return {"error": "Events can only be scheduled three weeks ahead - the "
                         "archive is wiped every term and so is the calendar."}
    try:
        minutes = max(15, min(240, int(d.get("minutes") or 60)))
    except (TypeError, ValueError):
        minutes = 60
    price = price_for(course["code"] if course else (d.get("subject") or "General"),
                      u["uid"])
    try:
        asked_rate = int(d.get("rate") or 0)
    except (TypeError, ValueError):
        asked_rate = 0
    eid = nid("ev_")
    EVENTS[eid] = {
        "id": eid, "title": title["text"].strip()[:80],
        "subject": subject["text"].strip()[:40],
        "course": course["code"] if course else None,
        "school": u.get("school") or "",
        "kind": kind, "doc": doc,
        "tutor": {"uid": u["uid"], "name": u["name"]},
        "starts": starts, "minutes": minutes,
        "rate": max(price["min"], min(500, asked_rate)),
        "price": price, "fee_rate": price["fee_rate"],
        "state": "scheduled", "room": None,
        "tickets": {},            # uid -> {paid, value, at}
        "gross": 0,               # credits held in escrow
        "created": now(), "term": term_of(), "reminded": [],
    }
    announce_event(EVENTS[eid], "scheduled")
    return {"ok": True, "event": event_public(EVENTS[eid], u)}


def announce_event(ev, why):
    """The thing that fills the room. "Someone scheduled an event" is noise;
    "your CHEM*1040 TA is running an exam review on Thursday" is not."""
    key = course_key(ev.get("course") or ev.get("subject") or "")
    when = time.strftime("%a %-I:%M%p", time.localtime(ev["starts"])) \
        if hasattr(time, "strftime") else ""
    if why == "scheduled":
        text = "%s is running %s - %s, %s. %s at the door." % (
            ev["tutor"]["name"], ev.get("course") or ev["subject"],
            ev["title"], when, dollars(DOOR_BASE))
    elif why == "soon":
        mins = max(1, int((ev["starts"] - now()) / 60))
        text = "%s starts in %d min - %s" % (
            ev.get("course") or ev["subject"], mins, ev["title"])
    else:
        text = "%s is live now - %s" % (ev.get("course") or ev["subject"], ev["title"])
    for u in USERS.values():
        if u["uid"] == ev["tutor"]["uid"]:
            continue
        interested = any(course_key(c) == key for c in (u.get("courses") or [])) \
            or has_ticket(ev, u)
        if interested:
            notify(u["uid"], "event", text, ev.get("room"))


def h_events(d):
    u = USERS.get(d.get("uid"))
    event_sweep()
    rows = [event_public(e, u) for e in EVENTS.values()
            if e["state"] in ("scheduled", "live")]
    rows.sort(key=lambda e: (e["state"] != "live", e["starts"]))
    return {"events": rows, "term": term_public(),
            "door": DOOR_BASE, "door_text": dollars(DOOR_BASE),
            "your_door": door_price(u),
            "plan": (u or {}).get("plan") or "free"}


def h_ticket(d):
    """Buy a way in. The credits leave your wallet now and sit in escrow."""
    u = USERS.get(d.get("uid"))
    ev = EVENTS.get(d.get("id"))
    if not u or not ev:
        return {"error": "no such event"}
    if ev["state"] not in ("scheduled", "live"):
        return {"error": "that event is over"}
    if u["uid"] == ev["tutor"]["uid"]:
        return {"error": "it is your event - you do not need a ticket"}
    if has_ticket(ev, u):
        return {"ok": True, "me": u, "already": True,
                "event": event_public(ev, u)}
    paid = door_price(u)
    if u["credits"] < paid:
        return {"error": "the door is %d credits (%s) and you have %d"
                         % (paid, dollars(paid), u["credits"])}
    u["credits"] -= paid
    u["spent"] = u.get("spent", 0) + paid
    value = door_value(u)
    ev["tickets"][u["uid"]] = {"paid": paid, "value": value, "at": now(),
                               "plan": u.get("plan") or "free"}
    ev["gross"] += value
    u.setdefault("tickets", []).append(ev["id"])
    notify(ev["tutor"]["uid"], "ticket",
           "%s bought a ticket to %s (%d sold)"
           % (u["name"], ev["title"], len(ev["tickets"])))
    return {"ok": True, "me": u, "paid": paid, "event": event_public(ev, u)}


def h_go_live(d):
    """Turn a scheduled event into a live room. Only the tutor can."""
    u = USERS.get(d.get("uid"))
    ev = EVENTS.get(d.get("id"))
    if not u or not ev:
        return {"error": "no such event"}
    if u["uid"] != ev["tutor"]["uid"]:
        return {"error": "only the tutor can start their own event"}
    if ev["state"] == "live" and ROOMS.get(ev.get("room") or ""):
        return {"room": room_public(ROOMS[ev["room"]]), "event": event_public(ev, u)}
    if ev["state"] != "scheduled":
        return {"error": "that event is over"}
    out = h_create({"uid": u["uid"], "title": ev["title"], "subject": ev["subject"],
                    "course": ev.get("course") or "", "kind": ev["kind"],
                    "doc": ev.get("doc") or "", "rate": ev["rate"]})
    if out.get("error"):
        return out
    rid = out["room"]["id"]
    ROOMS[rid]["event"] = ev["id"]
    ev["room"] = rid
    ev["state"] = "live"
    announce_event(ev, "live")
    return {"room": room_public(ROOMS[rid]), "event": event_public(ev, u)}


def h_cancel_event(d):
    u = USERS.get(d.get("uid"))
    ev = EVENTS.get(d.get("id"))
    if not u or not ev:
        return {"error": "no such event"}
    if u["uid"] != ev["tutor"]["uid"] and not u.get("is_owner"):
        return {"error": "only the tutor can call off their own event"}
    if ev["state"] != "scheduled":
        return {"error": "you can only call off an event that has not started"}
    refund_event(ev, "%s called off %s" % (ev["tutor"]["name"], ev["title"]))
    return {"ok": True, "refunded": True}


def refund_event(ev, why):
    """Everybody gets their money back, and is told why."""
    for uid, t in list(ev["tickets"].items()):
        buyer = USERS.get(uid)
        if buyer is not None and t["paid"]:
            buyer["credits"] += t["paid"]
            buyer["spent"] = max(0, buyer.get("spent", 0) - t["paid"])
        if buyer is not None:
            notify(uid, "refund", "%s - your %d credits are back."
                                  % (why, t["paid"]))
    ev["tickets"] = {}
    ev["gross"] = 0
    ev["state"] = "cancelled"
    return True


def door_check(room, u):
    """Standing between the door and the room."""
    ev = event_of(room)
    if not ev:
        return None
    if u["uid"] == room["tutor"]["uid"] or has_ticket(ev, u):
        return None
    price = door_price(u)
    return {"error": "This one has a door: %d credits (%s) to get in."
                     % (price, dollars(price)),
            "door": price, "event": event_public(ev, u)}


def event_badge(room):
    ev = event_of(room)
    if not ev:
        return None
    return {"id": ev["id"], "sold": len(ev["tickets"]), "pot": ev["gross"],
            "door": DOOR_BASE, "door_text": dollars(DOOR_BASE),
            "starts": ev["starts"], "title": ev["title"]}


def settle_event(room):
    """The session happened, so the door money is the tutor's."""
    ev = event_of(room)
    if not ev or ev["state"] != "live":
        return None
    gross = ev["gross"]
    fee = int(round(gross * PLATFORM_FEE))
    tutor = USERS.get(ev["tutor"]["uid"])
    if tutor is not None and gross:
        tutor["credits"] += gross - fee
        tutor["earned"] += gross - fee
        notify(tutor["uid"], "door",
               "%d tickets to %s: +%d cr after the %d%% fee"
               % (len(ev["tickets"]), ev["title"], gross - fee,
                  int(PLATFORM_FEE * 100)))
    room["stats"]["door"] = gross - fee
    room["stats"]["fees"] += fee
    ev["state"] = "ended"
    return {"sold": len(ev["tickets"]), "gross": gross, "fee": fee,
            "tutor": gross - fee}


def event_sweep():
    """Reminders on the way up, refunds on the way down."""
    for ev in list(EVENTS.values()):
        if ev["term"] != term_of():
            if ev["state"] == "scheduled":
                refund_event(ev, "%s belonged to last term" % ev["title"])
            EVENTS.pop(ev["id"], None)
            continue
        if ev["state"] == "scheduled":
            left = ev["starts"] - now()
            for mark in REMIND_AT:
                if left <= mark and mark not in ev["reminded"]:
                    ev["reminded"].append(mark)
                    announce_event(ev, "soon")
                    break
            if left < -EVENT_GRACE:
                refund_event(ev, "%s never started" % ev["title"])
        elif ev["state"] == "live":
            room = ROOMS.get(ev.get("room") or "")
            if room is None or not room.get("live"):
                settle_event(room) if room else None
                ev["state"] = "ended"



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

# Failing open is right for speech - a broken moderator must not silence a room.
# But a server that fails open while the panel says "On" is worse than one that
# says "Off": the host believes messages are being reviewed when not one is. So
# the key is checked once at startup, and if the API rejects it the reviewer is
# turned off and says exactly why, here and in the host panel.
AI_STATUS = "no key set" if not AI_KEY else "checking the key..."
AI_AUTH_FAILS = 0
AI_AUTH_GIVE_UP = 3     # consecutive 401/403s before we stop claiming to moderate


def ai_off(why):
    global AI_ON, AI_STATUS
    AI_ON = False
    AI_STATUS = why
    print("Model review OFF: %s" % why, flush=True)


def ai_probe():
    """One cheap call at startup to find out whether the key actually works.
    In a thread, so a slow or hanging API cannot stop the server booting."""
    global AI_STATUS
    verdict = ai_review("hello", probe=True)
    if not AI_ON:                      # ai_review already turned it off: 401/403
        return
    if verdict == "__error__":
        AI_STATUS = "on, but the first check failed - watch the error count"
        print("Model review: key accepted? unknown, first call failed", flush=True)
    else:
        AI_STATUS = "on (%s), key checked at startup" % AI_MODEL
        print("Model review ON (%s): key accepted." % AI_MODEL, flush=True)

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


def ai_review(text, probe=False):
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
    global AI_AUTH_FAILS
    try:
        with urllib.request.urlopen(req, timeout=12) as r:
            out = json.loads(r.read().decode("utf-8"))
        parts = out.get("content") or []
        word = (parts[0].get("text", "") if parts else "").strip().lower()
        AI_AUTH_FAILS = 0
    except urllib.error.HTTPError as e:
        _ai_stats["errors"] += 1
        print("moderation call failed: %r" % (e,), flush=True)
        if e.code in (401, 403):
            # the key is wrong, and no amount of retrying fixes a wrong key
            AI_AUTH_FAILS += 1
            if probe or AI_AUTH_FAILS >= AI_AUTH_GIVE_UP:
                ai_off("the API rejected the key (HTTP %d). Nothing is being "
                       "reviewed by the model. Check ANTHROPIC_API_KEY." % e.code)
        return "__error__"
    except Exception as e:
        _ai_stats["errors"] += 1
        print("moderation call failed: %r" % (e,), flush=True)
        return "__error__"
    if word.startswith("abuse"):
        return "abuse"
    if word.startswith("distress"):
        return "distress"
    return "ok"


def ai_check(rid, uid, seq, text):
    """Runs in its own thread, after the message is already on screen."""
    verdict = ai_review(text)
    if verdict == "__error__":
        return          # the call failed: nothing was reviewed, nobody is punished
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
                sweep_archive()      # the term turning over wipes the archive
                event_sweep()        # reminders out, no-shows refunded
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
    apps = sorted(APPS.values(), key=lambda a: a["at"], reverse=True)
    return {"pending": sorted(PENDING.values(), key=lambda x: x["at"]),
            "apps": [a for a in apps if a["state"] == "pending"],
            "decided": [dict(a, resume="", creds=a["creds"][:1])
                        for a in apps if a["state"] != "pending"][:12],
            "live_tutors": live_tutors(),
            "codes": sorted(TUTOR_CODES),
            "alerts": list(reversed(ALERTS[-12:])),
            "survey": survey_summary(),
            "ai": {"on": AI_ON, "model": AI_MODEL if AI_ON else None,
                   "status": AI_STATUS, "key_set": bool(AI_KEY),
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
    "pricing": h_pricing, "apply": h_apply, "my_app": h_my_app,
    "survey": h_survey, "survey_results": h_survey_results,
    "set_school": h_set_school,
    "app_decide": h_app_decide, "profile": h_profile, "rate": h_rate,
    "plans": h_plans, "subscribe": h_subscribe, "archive": h_archive,
    "unlock": h_unlock,
    "schedule": h_schedule, "events": h_events, "ticket": h_ticket,
    "go_live": h_go_live, "cancel_event": h_cancel_event,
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
        if u.path == "/api/survey.csv":
            q = parse_qs(u.query)
            with LOCK:
                who = USERS.get(q.get("uid", [""])[0])
                if not who or not who.get("is_owner"):
                    return self._send(403, json.dumps({"error": "host only"}))
                body = survey_csv()
            return self._send(200, body, "text/csv; charset=utf-8")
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
    print("Pricing: 5 subject tiers %s, exam period right now: %s"
          % (sorted(TIER_BASE.values()), "yes" if exam_now() else "no"), flush=True)
    if AI_ON:
        print("Model review: key found (%s), max %d messages/min. Checking it..."
              % (AI_MODEL, AI_MAX_PER_MIN), flush=True)
        threading.Thread(target=ai_probe, daemon=True).start()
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
