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

LOCK = threading.Lock()
USERS = {}                # uid -> user
ROOMS = {}                # rid -> room


def now():
    return time.time()


def nid(prefix):
    return prefix + uuid.uuid4().hex[:8]


# ---------------------------------------------------------------- state helpers

def make_user(name, credits=START_CREDITS):
    uid = nid("u_")
    USERS[uid] = {"uid": uid, "name": name, "credits": credits,
                  "earned": 0, "spent": 0, "answered": 0}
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
    u = make_user(name)
    return {"me": u}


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
    rid = nid("r_")
    ROOMS[rid] = {
        "id": rid,
        "title": (d.get("title") or "Study session").strip()[:80],
        "subject": (d.get("subject") or "General").strip()[:40],
        "rate": max(1, min(500, int(d.get("rate") or 10))),
        "tutor": {"uid": u["uid"], "name": u["name"]},
        "live": True,
        "created": now(),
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
    push(room, {"type": "chat", "uid": u["uid"], "name": u["name"], "text": text,
                "tutor": u["uid"] == room["tutor"]["uid"]})
    return {"ok": True}


def h_ask(d):
    room = ROOMS.get(d.get("room"))
    u = USERS.get(d.get("uid"))
    text = (d.get("text") or "").strip()[:600]
    if not room or not u or not text:
        return {"error": "bad question"}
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


def h_answer(d):
    """Tutor marks a question answered; escrow is released, platform takes a cut."""
    room = ROOMS.get(d.get("room"))
    u = USERS.get(d.get("uid"))
    if not room or not u or u["uid"] != room["tutor"]["uid"]:
        return {"error": "only the tutor can answer"}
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
        path = "app.html" if u.path in ("/", "/index.html") else u.path.lstrip("/")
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
    print("StudyStream prototype listening on port %d" % PORT)
    ThreadingHTTPServer(("0.0.0.0", PORT), Handler).serve_forever()
