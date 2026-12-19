#!/usr/bin/env python3
"""Garage Trivia Buzzer - Python standard library only. No pip installs."""
import json, os, random, secrets, socket, string, threading, time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.parse import urlparse, parse_qs

BASE = os.path.dirname(os.path.abspath(__file__))
CONFIG = {}
try:
    with open(os.path.join(BASE, "config.json"), encoding="utf-8") as f:
        CONFIG = json.load(f)
except Exception:
    pass
MODE = os.environ.get("MODE", CONFIG.get("mode", "local"))          # local | hosted
PORT = int(os.environ.get("PORT", CONFIG.get("port", 8765)))
HOST_PIN = os.environ.get("HOST_PIN", CONFIG.get("host_pin", "1234"))
WIFI_SSID = os.environ.get("WIFI_SSID", CONFIG.get("wifi_ssid", "TRIVIA-NIGHT"))
WIFI_PASS = os.environ.get("WIFI_PASS", CONFIG.get("wifi_password", "trivia123"))
PUBLIC_URL = os.environ.get("PUBLIC_URL", CONFIG.get("public_url", "")).rstrip("/")
DISCUSS_S = float(CONFIG.get("discuss_seconds", 10))
ANSWER_S = float(CONFIG.get("answer_seconds", 5))
TEAM_DEFS = [("Team 1", "#e74c3c"), ("Team 2", "#3498db"), ("Team 3", "#2ecc71"),
             ("Team 4", "#f39c12"), ("Team 5", "#9b59b6")]

lock = threading.RLock()
rooms = {}
subscribers = {}  # room code -> list of queues (simple list of dicts with event)


def new_room(code, pin):
    return {
        "code": code, "pin": pin, "phase": "lobby",  # lobby|discuss|armed|buzzed|steal|reveal
        "teams": [{"name": n, "color": c, "score": 0, "holder": None, "wager": None}
                  for n, c in TEAM_DEFS],
        "questions": [], "q_index": -1, "current": None,
        "buzzed_team": None, "excluded": [], "armed_at": None,
        "deadline": None, "message": "", "multiplier": 1, "steal": False,
        "last_result": None, "version": 0,
    }


def get_room(code):
    code = (code or "").upper()
    if MODE == "local":
        code = "LOCAL"
    return rooms.get(code)


if MODE == "local":
    rooms["LOCAL"] = new_room("LOCAL", HOST_PIN)
    # load saved questions if host added some previously
    qfile = os.path.join(BASE, "questions.json")
    try:
        with open(qfile, encoding="utf-8") as f:
            rooms["LOCAL"]["questions"] = json.load(f)
    except Exception:
        rooms["LOCAL"]["questions"] = []


def save_questions(room):
    if MODE != "local":
        return
    try:
        with open(os.path.join(BASE, "questions.json"), "w", encoding="utf-8") as f:
            json.dump(room["questions"], f, ensure_ascii=False, indent=1)
    except Exception:
        pass


def public_state(room):
    cur = room["current"]
    q = None
    if cur is not None:
        q = {"question": cur["question"], "choices": cur["choices"],
             "points": cur.get("points", 100)}
        if room["phase"] == "reveal":
            q["answer"] = cur["answer"]
    return {
        "mode": MODE, "code": room["code"], "phase": room["phase"],
        "teams": [{"name": t["name"], "color": t["color"], "score": t["score"],
                   "has_buzzer": t["holder"] is not None, "wager": t["wager"]}
                  for t in room["teams"]],
        "question": q, "q_number": room["q_index"] + 1,
        "q_total": len(room["questions"]), "buzzed_team": room["buzzed_team"],
        "excluded": room["excluded"], "deadline": room["deadline"],
        "message": room["message"], "multiplier": room["multiplier"],
        "steal": room["steal"], "last_result": room["last_result"],
        "now": time.time(), "version": room["version"],
        "wifi_ssid": WIFI_SSID if MODE == "local" else "",
        "wifi_password": WIFI_PASS if MODE == "local" else "",
    }


def broadcast(room):
    room["version"] += 1
    data = json.dumps(public_state(room))
    for sub in list(subscribers.get(room["code"], [])):
        sub["data"] = data
        sub["event"].set()


def schedule(room, delay, fn, token):
    def run():
        time.sleep(delay)
        with lock:
            if room.get("_timer_token") == token:
                fn(room)
                broadcast(room)
    threading.Thread(target=run, daemon=True).start()


def arm_buzzers(room):
    if room["phase"] not in ("discuss",):
        return
    room["phase"] = "armed"
    room["armed_at"] = time.time()
    room["deadline"] = None
    room["message"] = "Buzzers armed!"


def answer_timeout(room):
    if room["phase"] != "buzzed":
        return
    apply_wrong(room, room["buzzed_team"], timeout=True)


def apply_wrong(room, team_idx, timeout=False):
    cur = room["current"]
    base = cur.get("points", 100) * room["multiplier"]
    wager = room["teams"][team_idx].get("wager")
    stake = wager if wager else base
    penalty = int(stake // 2) if not room["steal"] else int(stake // 4)
    room["teams"][team_idx]["score"] -= penalty
    room["last_result"] = {"team": team_idx, "correct": False, "delta": -penalty,
                           "timeout": timeout}
    room["excluded"].append(team_idx)
    remaining = [i for i in range(len(room["teams"])) if i not in room["excluded"]]
    room["buzzed_team"] = None
    if remaining:
        room["phase"] = "steal"
        room["steal"] = True
        room["armed_at"] = time.time()
        room["deadline"] = None
        room["message"] = "Wrong! Steal chance - buzz in!"
    else:
        room["phase"] = "reveal"
        room["message"] = "Nobody got it."


def apply_correct(room, team_idx, buzz_at):
    cur = room["current"]
    base = cur.get("points", 100) * room["multiplier"]
    wager = room["teams"][team_idx].get("wager")
    if wager:
        delta = int(wager)
    elif room["steal"]:
        delta = int(base // 2)
    else:
        speed = max(0.0, 5.0 - (buzz_at - (room["armed_at"] or buzz_at)))
        delta = int(base + round(speed * 10))  # up to +50 speed bonus
    room["teams"][team_idx]["score"] += delta
    room["last_result"] = {"team": team_idx, "correct": True, "delta": delta}
    room["phase"] = "reveal"
    room["deadline"] = None
    room["message"] = f"{room['teams'][team_idx]['name']} +{delta}!"


def valid_question(q):
    return (isinstance(q, dict) and isinstance(q.get("question"), str) and q["question"].strip()
            and isinstance(q.get("choices"), list) and len(q["choices"]) == 4
            and all(isinstance(c, str) and c.strip() for c in q["choices"])
            and isinstance(q.get("answer"), int) and 0 <= q["answer"] <= 3)


def clean_question(q):
    return {"question": q["question"].strip(),
            "choices": [c.strip() for c in q["choices"]],
            "answer": q["answer"],
            "points": int(q.get("points", 100)) if str(q.get("points", 100)).isdigit() else 100}


def local_ip():
    try:
        s = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
        s.connect(("192.168.137.1", 80))  # Windows hotspot gateway guess, no traffic sent
        ip = s.getsockname()[0]
        s.close()
        return ip
    except Exception:
        return "127.0.0.1"


def read_page(name):
    with open(os.path.join(BASE, name), encoding="utf-8") as f:
        return f.read()


class Handler(BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"

    def log_message(self, *a):
        pass

    def send_body(self, body, ctype="text/html; charset=utf-8", code=200):
        if isinstance(body, str):
            body = body.encode("utf-8")
        self.send_response(code)
        self.send_header("Content-Type", ctype)
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", "no-store")
        self.end_headers()
        self.wfile.write(body)

    def send_json(self, obj, code=200):
        self.send_body(json.dumps(obj), "application/json", code)

    def do_GET(self):
        u = urlparse(self.path)
        qs = parse_qs(u.query)
        path = u.path
        if path in ("/", "/play"):
            return self.send_body(read_page("play.html"))
        if path == "/tv":
            return self.send_body(read_page("tv.html"))
        if path == "/host":
            return self.send_body(read_page("host.html"))
        if path == "/qrcode.js":
            return self.send_body(read_page("qrcode.js"), "application/javascript")
        if path == "/api/info":
            return self.send_json({"mode": MODE, "local_ip": local_ip(), "port": PORT,
                                   "public_url": PUBLIC_URL,
                                   "wifi_ssid": WIFI_SSID if MODE == "local" else ""})
        if path == "/api/state":
            with lock:
                room = get_room(qs.get("room", [""])[0])
                if not room:
                    return self.send_json({"error": "room not found"}, 404)
                st = public_state(room)
                if qs.get("pin", [""])[0] == room["pin"]:
                    st["questions"] = room["questions"]
                return self.send_json(st)
        if path == "/api/events":
            return self.events(qs.get("room", [""])[0])
        return self.send_body("Not found", code=404)

    def events(self, code):
        with lock:
            room = get_room(code)
            if not room:
                return self.send_json({"error": "room not found"}, 404)
            sub = {"event": threading.Event(), "data": json.dumps(public_state(room))}
            subscribers.setdefault(room["code"], []).append(sub)
        try:
            self.send_response(200)
            self.send_header("Content-Type", "text/event-stream")
            self.send_header("Cache-Control", "no-store")
            self.end_headers()
            while True:
                sub["event"].wait(timeout=15)
                sub["event"].clear()
                payload = f"data: {sub['data']}\n\n".encode()
                self.wfile.write(payload)
                self.wfile.flush()
        except Exception:
            pass
        finally:
            with lock:
                lst = subscribers.get(room["code"], [])
                if sub in lst:
                    lst.remove(sub)

    def do_POST(self):
        u = urlparse(self.path)
        length = int(self.headers.get("Content-Length", 0))
        raw = self.rfile.read(length) if length else b"{}"
        try:
            body = json.loads(raw or b"{}")
        except Exception:
            body = {}
        with lock:
            result, code = self.handle_api(u.path, body)
        self.send_json(result, code)

    def handle_api(self, path, b):
        if path == "/api/create-room":
            if MODE == "local":
                return {"code": "LOCAL", "pin": HOST_PIN}, 200
            code = "".join(random.choices(string.ascii_uppercase + string.digits, k=4))
            while code in rooms:
                code = "".join(random.choices(string.ascii_uppercase + string.digits, k=4))
            pin = "".join(random.choices(string.digits, k=4))
            rooms[code] = new_room(code, pin)
            return {"code": code, "pin": pin}, 200

        room = get_room(b.get("room", ""))
        if not room:
            return {"error": "room not found"}, 404

        def host_ok():
            return str(b.get("pin", "")) == room["pin"]

        if path == "/api/join":
            team = b.get("team")
            if not isinstance(team, int) or not (0 <= team < len(room["teams"])):
                return {"error": "bad team"}, 400
            token = b.get("token") or secrets.token_hex(8)
            holder = room["teams"][team]["holder"]
            if holder and holder != token:
                return {"error": "That team already has a buzzer phone. "
                                   "Ask the host to release it, or pick another team."}, 409
            room["teams"][team]["holder"] = token
            broadcast(room)
            return {"token": token, "team": team}, 200

        if path == "/api/release":
            team = b.get("team")
            if isinstance(team, int) and 0 <= team < len(room["teams"]):
                if host_ok() or room["teams"][team]["holder"] == b.get("token"):
                    room["teams"][team]["holder"] = None
                    broadcast(room)
                    return {"ok": True}, 200
            return {"error": "not allowed"}, 403

        if path == "/api/buzz":
            team = b.get("team")
            if room["phase"] not in ("armed", "steal"):
                return {"error": "buzzers not armed", "phase": room["phase"]}, 409
            if not isinstance(team, int) or room["teams"][team]["holder"] != b.get("token"):
                return {"error": "not the buzzer holder"}, 403
            if team in room["excluded"]:
                return {"error": "team excluded this question"}, 409
            room["buzzed_team"] = team
            room["_buzz_at"] = time.time()
            room["phase"] = "buzzed"
            room["deadline"] = time.time() + ANSWER_S
            room["message"] = f"{room['teams'][team]['name']} buzzed in!"
            token = secrets.token_hex(4)
            room["_timer_token"] = token
            schedule(room, ANSWER_S + 0.05, answer_timeout, token)
            broadcast(room)
            return {"ok": True, "buzzed_team": team}, 200

        if path == "/api/answer":
            team = b.get("team")
            if room["phase"] != "buzzed" or room["buzzed_team"] != team:
                return {"error": "not your turn"}, 409
            if room["teams"][team]["holder"] != b.get("token"):
                return {"error": "not the buzzer holder"}, 403
            room["_timer_token"] = None
            if b.get("choice") == room["current"]["answer"]:
                apply_correct(room, team, room.get("_buzz_at", time.time()))
            else:
                apply_wrong(room, team)
            broadcast(room)
            return {"ok": True, "phase": room["phase"]}, 200

        # ---- host-only below ----
        if not host_ok():
            return {"error": "bad host PIN"}, 403

        if path == "/api/host/questions":
            action = b.get("action")
            if action == "add":
                if not valid_question(b.get("question", {})):
                    return {"error": "question needs text, 4 choices, answer 0-3"}, 400
                room["questions"].append(clean_question(b["question"]))
            elif action == "import":
                qs = b.get("questions")
                if not isinstance(qs, list) or not all(valid_question(q) for q in qs):
                    return {"error": "import must be a JSON list of "
                                       "{question, choices[4], answer}"}, 400
                room["questions"].extend(clean_question(q) for q in qs)
            elif action == "delete":
                i = b.get("index")
                if isinstance(i, int) and 0 <= i < len(room["questions"]):
                    room["questions"].pop(i)
            elif action == "clear":
                room["questions"] = []
            else:
                return {"error": "unknown action"}, 400
            save_questions(room)
            broadcast(room)
            return {"ok": True, "count": len(room["questions"])}, 200

        if path == "/api/host/next":
            if not room["questions"]:
                return {"error": "No questions yet. Add questions first."}, 400
            nxt = room["q_index"] + 1
            if nxt >= len(room["questions"]):
                room["phase"] = "lobby"
                room["current"] = None
                room["message"] = "Game over!"
                broadcast(room)
                return {"ok": True, "done": True}, 200
            room["q_index"] = nxt
            room["current"] = room["questions"][nxt]
            room["phase"] = "discuss"
            room["excluded"] = []
            room["buzzed_team"] = None
            room["steal"] = False
            room["last_result"] = None
            room["multiplier"] = 2 if b.get("double") else 1
            for t in room["teams"]:
                t["wager"] = None
            room["deadline"] = time.time() + DISCUSS_S
            room["message"] = "Discuss with your team..."
            token = secrets.token_hex(4)
            room["_timer_token"] = token
            schedule(room, DISCUSS_S + 0.05, arm_buzzers, token)
            broadcast(room)
            return {"ok": True, "q_number": nxt + 1}, 200

        if path == "/api/host/arm":
            room["_timer_token"] = None
            if room["phase"] == "discuss":
                arm_buzzers(room)
            broadcast(room)
            return {"ok": True, "phase": room["phase"]}, 200

        if path == "/api/host/reveal":
            room["_timer_token"] = None
            room["phase"] = "reveal"
            room["deadline"] = None
            broadcast(room)
            return {"ok": True}, 200

        if path == "/api/host/lobby":
            room["_timer_token"] = None
            room["phase"] = "lobby"
            room["current"] = None
            room["message"] = ""
            broadcast(room)
            return {"ok": True}, 200

        if path == "/api/host/score":
            team, delta = b.get("team"), b.get("delta")
            if isinstance(team, int) and isinstance(delta, int):
                room["teams"][team]["score"] += delta
                broadcast(room)
                return {"ok": True}, 200
            return {"error": "bad score adjust"}, 400

        if path == "/api/host/rename":
            team, name = b.get("team"), str(b.get("name", "")).strip()[:24]
            if isinstance(team, int) and name:
                room["teams"][team]["name"] = name
                broadcast(room)
                return {"ok": True}, 200
            return {"error": "bad rename"}, 400

        if path == "/api/host/wager":
            team, wager = b.get("team"), b.get("wager")
            if isinstance(team, int) and isinstance(wager, int) and wager >= 0:
                room["teams"][team]["wager"] = wager or None
                broadcast(room)
                return {"ok": True}, 200
            return {"error": "bad wager"}, 400

        if path == "/api/host/reset":
            pin, code, qs = room["pin"], room["code"], room["questions"]
            fresh = new_room(code, pin)
            fresh["questions"] = qs
            rooms[code] = fresh
            broadcast(fresh)
            return {"ok": True}, 200

        return {"error": "unknown endpoint"}, 404


if __name__ == "__main__":
    server = ThreadingHTTPServer(("0.0.0.0", PORT), Handler)
    print(f"Garage Trivia Buzzer ({MODE}) on port {PORT}")
    if MODE == "local":
        print(f"  TV page:    http://localhost:{PORT}/tv")
        print(f"  Host page:  http://localhost:{PORT}/host  (PIN {HOST_PIN})")
        print(f"  Phones:     http://{local_ip()}:{PORT}/  (after joining Wi-Fi '{WIFI_SSID}')")
    server.serve_forever()
