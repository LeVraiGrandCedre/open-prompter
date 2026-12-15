#!/usr/bin/env python3
"""
Prompteur web (Python 3.7+, bibliotheque standard uniquement)

Lancer :  python3 prompteur.py
Maitre (ordinateur qui ecrit et pilote) :  http://IP-DU-MAC:3000
Tablette (prompteur miroir) :              http://IP-DU-MAC:3000/prompter

Options (variables d'environnement) :
  PORT=3001   autre port
  PIN=1234    code d'acces (a saisir une fois sur chaque appareil)
"""

import hmac
import json
import os
import queue
import signal
import socket
import sys
import threading
import time
from http.cookies import SimpleCookie
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.parse import parse_qs, quote, urlparse

if sys.version_info < (3, 7):
    sys.exit("Python 3.7 ou plus recent est necessaire.")

try:
    PORT = int(os.environ.get("PORT", "3000"))
except ValueError:
    sys.exit("PORT doit etre un nombre, par exemple : PORT=3001 python3 prompteur.py")
PIN = os.environ.get("PIN", "").strip()
STATE_FILE = os.path.join(os.path.dirname(os.path.abspath(__file__)), "prompteur-etat.json")
MAX_BODY = 5 * 1024 * 1024
MAX_QUEUE = 500  # messages en attente par ecran avant de le deconnecter

# ---------------------------------------------------------------- journal


def log(msg):
    print("[%s] %s" % (time.strftime("%H:%M:%S"), msg), flush=True)


# ---------------------------------------------------------------- etat


def is_num(v):
    return isinstance(v, (int, float)) and not isinstance(v, bool) and v == v and abs(v) != float("inf")


def is_int(v):
    return isinstance(v, int) and not isinstance(v, bool)


DEFAULTS = {
    "text": "## Introduction\nEcris ou colle ton texte ici.\n\n[Les lignes entre crochets sont des indications, elles s'affichent en couleur.]\n\n## Suite\nUne ligne qui commence par ## devient une section : tu peux y sauter depuis le poste maitre.\n\nLe texte defile sur la tablette pendant que tu parles.",
    "playing": False,
    "speed": 150,
    "boost": 1,
    "fontSize": 72,
    "width": 90,
    "mirrorH": True,
    "mirrorV": False,
    "anchor": 35,
    "countdown": 0,
    "fade": True,
    "progress": 0,
    "line": 0,
    "scrollLen": 0,
    "resetId": 0,
}

RULES = {
    "text": lambda v: isinstance(v, str) and len(v) <= 1000000,
    "playing": lambda v: isinstance(v, bool),
    "speed": lambda v: is_num(v) and 40 <= v <= 400,  # mots par minute
    "boost": lambda v: is_num(v) and 0.25 <= v <= 3,  # acceleration ou frein momentane (1 = normal)
    "fontSize": lambda v: is_num(v) and 20 <= v <= 300,
    "width": lambda v: is_num(v) and 30 <= v <= 100,
    "mirrorH": lambda v: isinstance(v, bool),
    "mirrorV": lambda v: isinstance(v, bool),
    "anchor": lambda v: is_num(v) and 10 <= v <= 60,
    "countdown": lambda v: is_int(v) and 0 <= v <= 10,
    "fade": lambda v: isinstance(v, bool),
    "progress": lambda v: is_num(v) and 0 <= v <= 1,
    "line": lambda v: is_int(v) and 0 <= v <= 1000000,
    "scrollLen": lambda v: is_num(v) and 0 <= v <= 100000000,
    "seek": lambda v: is_num(v) and 0 <= v <= 1,
    "seekLine": lambda v: is_int(v) and 0 <= v <= 1000000,
    "nudge": lambda v: is_num(v) and abs(v) <= 500,
}

# Commandes ponctuelles : diffusees aux ecrans mais jamais gardees dans l'etat.
TRANSIENT = {"seek", "seekLine", "nudge"}
# Reglages conserves d'un lancement a l'autre.
PERSISTED = ("text", "speed", "fontSize", "width", "mirrorH", "mirrorV", "anchor", "countdown", "fade")

state = dict(DEFAULTS)
state_lock = threading.RLock()

try:
    with open(STATE_FILE, "r", encoding="utf-8") as f:
        saved = json.load(f)
    if isinstance(saved, dict):
        if saved.get("v") != 2:
            saved.pop("speed", None)  # anciennes versions : vitesse abstraite de 1 a 100, sans rapport avec les mots par minute
        for k in PERSISTED:
            if k in saved and RULES[k](saved[k]):
                state[k] = saved[k]
except (OSError, ValueError):
    pass  # premier lancement

_save_timer = None
_save_lock = threading.Lock()


def save_now():
    """Ecriture atomique : un plantage en cours d'ecriture ne corrompt jamais le fichier."""
    with state_lock:
        data = {k: state[k] for k in PERSISTED}
        data["v"] = 2
    tmp = STATE_FILE + ".tmp"
    with _save_lock:
        try:
            with open(tmp, "w", encoding="utf-8") as f:
                json.dump(data, f, ensure_ascii=False)
            os.replace(tmp, STATE_FILE)
        except OSError as err:
            log("Sauvegarde impossible : %s" % err)


def schedule_save():
    global _save_timer
    if _save_timer is not None:
        _save_timer.cancel()
    _save_timer = threading.Timer(0.5, save_now)
    _save_timer.daemon = True
    _save_timer.start()


# ---------------------------------------------------------------- temps reel (SSE)


class Client:
    """Un ecran connecte. Chaque ecran a sa file d'envoi : un appareil lent ne bloque jamais les autres."""

    def __init__(self, role, addr):
        self.role = role
        self.addr = addr
        self.alive = True
        self.q = queue.Queue(maxsize=MAX_QUEUE)

    def push(self, payload):
        if not self.alive:
            return
        try:
            self.q.put_nowait(payload)
        except queue.Full:
            self.close()

    def close(self):
        self.alive = False
        try:
            self.q.put_nowait(None)
        except queue.Full:
            pass


clients = []
clients_lock = threading.Lock()


def sse_bytes(event, data):
    return ("event: %s\ndata: %s\n\n" % (event, json.dumps(data))).encode("utf-8")


def broadcast(event, data):
    payload = sse_bytes(event, data)
    with clients_lock:
        targets = list(clients)
    for c in targets:
        c.push(payload)


def presence():
    with clients_lock:
        roles = [c.role for c in clients if c.alive]
    return {"prompters": roles.count("prompter"), "editors": roles.count("editor")}


# ---------------------------------------------------------------- pages

EDITOR_HTML = r'''@@EDITOR_HTML@@'''

PROMPTER_HTML = r'''@@PROMPTER_HTML@@'''

LOGIN_HTML = r'''<!doctype html>
<html lang="fr"><head><meta charset="utf-8"><meta name="viewport" content="width=device-width, initial-scale=1">
<title>Prompteur : code</title>
<style>
body{margin:0;min-height:100vh;display:flex;align-items:center;justify-content:center;background:#101215;color:#e9ebee;font:16px -apple-system,BlinkMacSystemFont,"Segoe UI",Roboto,sans-serif}
form{display:flex;flex-direction:column;gap:12px;width:260px}
input,button{font:inherit;padding:12px;border-radius:10px;border:1px solid #2b3037;background:#1f2329;color:#e9ebee}
button{background:#4f9dff;border-color:#4f9dff;color:#06121f;font-weight:650}
</style></head><body>
<form onsubmit="location.search='?pin='+encodeURIComponent(this.p.value);return false">
<div>Code d'acces du prompteur</div>
<input name="p" type="password" inputmode="numeric" autocomplete="off" autofocus>
<button>Entrer</button>
</form></body></html>
'''


def lan_urls():
    ips = []
    try:
        s = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
        s.connect(("10.255.255.255", 1))
        ips.append(s.getsockname()[0])
        s.close()
    except OSError:
        pass
    host = socket.gethostname()
    try:
        for info in socket.getaddrinfo(host, None, socket.AF_INET):
            ip = info[4][0]
            if not ip.startswith("127.") and ip not in ips:
                ips.append(ip)
    except OSError:
        pass
    urls = ["http://%s:%d" % (ip, PORT) for ip in ips]
    if host and host != "localhost":
        urls.append("http://%s:%d" % (host, PORT))
    return urls


def pin_query():
    return ("?pin=" + quote(PIN)) if PIN else ""


# ---------------------------------------------------------------- serveur HTTP


class Handler(BaseHTTPRequestHandler):
    server_version = "Prompteur"
    timeout = 30  # une requete ordinaire qui traine est abandonnee

    def setup(self):
        BaseHTTPRequestHandler.setup(self)
        try:
            self.connection.setsockopt(socket.IPPROTO_TCP, socket.TCP_NODELAY, 1)  # latence minimale
        except OSError:
            pass

    def log_message(self, *args):
        pass

    # -- acces
    def _authorized(self, query):
        self._set_cookie = False
        if not PIN:
            return True
        got = query.get("pin", [""])[0]
        if got and hmac.compare_digest(got.encode("utf-8"), PIN.encode("utf-8")):
            self._set_cookie = True
            return True
        try:
            morsel = SimpleCookie(self.headers.get("Cookie", "")).get("pk")
        except Exception:
            morsel = None
        return bool(morsel) and hmac.compare_digest(morsel.value.encode("utf-8"), PIN.encode("utf-8"))

    def _send(self, code, body=b"", ctype="text/plain; charset=utf-8"):
        self.send_response(code)
        self.send_header("Content-Type", ctype)
        self.send_header("Cache-Control", "no-store")
        self.send_header("X-Content-Type-Options", "nosniff")
        self.send_header("Referrer-Policy", "no-referrer")
        if getattr(self, "_set_cookie", False):
            self.send_header("Set-Cookie", "pk=%s; Path=/; Max-Age=2592000; SameSite=Lax" % quote(PIN))
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        if body:
            self.wfile.write(body)

    def _page(self, html):
        self._send(200, html.encode("utf-8"), "text/html; charset=utf-8")

    def do_GET(self):
        u = urlparse(self.path)
        query = parse_qs(u.query)
        ok = self._authorized(query)
        if u.path in ("/", "/prompter"):
            if not ok:
                return self._send(401, LOGIN_HTML.encode("utf-8"), "text/html; charset=utf-8")
            return self._page(EDITOR_HTML if u.path == "/" else PROMPTER_HTML)
        if u.path == "/favicon.ico":
            return self._send(204)
        if not ok:
            return self._send(401, b"Code requis")
        if u.path == "/events":
            return self._events(query)
        if u.path == "/api/info":
            urls = lan_urls()
            body = {"urls": urls, "prompter": [x + "/prompter" + pin_query() for x in urls]}
            return self._send(200, json.dumps(body).encode("utf-8"), "application/json")
        if u.path == "/api/state":
            with state_lock:
                snap = dict(state)
            return self._send(200, json.dumps(snap).encode("utf-8"), "application/json")
        self._send(404, b"Not found")

    def do_POST(self):
        u = urlparse(self.path)
        if not self._authorized(parse_qs(u.query)):
            return self._send(401, b"Code requis")
        if u.path != "/api/state":
            return self._send(404, b"Not found")
        try:
            n = int(self.headers.get("Content-Length", "0"))
        except ValueError:
            return self._send(400)
        if n < 0:
            return self._send(400)
        if n > MAX_BODY:
            return self._send(413)
        try:
            patch = json.loads(self.rfile.read(n).decode("utf-8"))
        except ValueError:
            return self._send(400)
        if not isinstance(patch, dict):
            return self._send(400)

        changed = {}
        with state_lock:
            for k, rule in RULES.items():
                if k in patch and rule(patch[k]):
                    if k not in TRANSIENT:
                        state[k] = patch[k]
                    changed[k] = patch[k]
            if patch.get("reset") is True:
                state["resetId"] += 1
                changed["resetId"] = state["resetId"]
            if changed:
                changed["from"] = str(patch.get("from") or "")[:40]
                broadcast("state", changed)  # sous verrou : l'ordre des messages est le meme pour tous
                if any(k in PERSISTED for k in changed):
                    schedule_save()
        self._send(204)

    def _events(self, query):
        role = query.get("role", [""])[0]
        if role not in ("prompter", "preview"):
            role = "editor"
        self.send_response(200)
        self.send_header("Content-Type", "text/event-stream")
        self.send_header("Cache-Control", "no-cache, no-transform")
        self.send_header("X-Accel-Buffering", "no")
        self.end_headers()

        sock = self.connection
        sock.settimeout(5)  # un envoi bloque plus de 5 s deconnecte cet ecran, pas les autres
        client = Client(role, self.client_address[0])
        client.push(b"retry: 1500\n\n")
        with state_lock:
            client.push(sse_bytes("state", dict(state)))
            with clients_lock:
                clients.append(client)
        if role != "preview":
            log("%s (%s)" % ("Tablette connectee" if role == "prompter" else "Poste maitre connecte", client.addr))
        broadcast("presence", presence())

        def watch():
            # detecte la fermeture cote navigateur sans attendre le prochain envoi
            while client.alive:
                try:
                    data = sock.recv(4096)
                except socket.timeout:
                    continue
                except OSError:
                    break
                if not data:
                    break
            client.close()

        threading.Thread(target=watch, daemon=True).start()
        try:
            while client.alive:
                try:
                    item = client.q.get(timeout=15)
                except queue.Empty:
                    item = b": ping\n\n"
                if item is None:
                    break
                try:
                    self.wfile.write(item)
                    self.wfile.flush()
                except OSError:
                    break
        finally:
            client.alive = False
            with clients_lock:
                if client in clients:
                    clients.remove(client)
            if role != "preview":
                log("%s (%s)" % ("Tablette deconnectee" if role == "prompter" else "Poste maitre deconnecte", client.addr))
            broadcast("presence", presence())


class Server(ThreadingHTTPServer):
    daemon_threads = True
    request_queue_size = 32


def _stop(*_):
    raise KeyboardInterrupt


def main():
    try:
        server = Server(("0.0.0.0", PORT), Handler)
    except OSError as err:
        if err.errno in (48, 98, 10048):
            sys.exit("Le port %d est deja utilise. Essaie : PORT=3001 python3 prompteur.py" % PORT)
        raise
    try:
        signal.signal(signal.SIGTERM, _stop)
    except (ValueError, OSError):
        pass
    q = pin_query()
    print("\nPrompteur pret.\n")
    print("Poste maitre (ecrit et pilote) :")
    for u in lan_urls():
        print("  " + u + q)
    print("\nTablette (prompteur miroir) :")
    for u in lan_urls():
        print("  " + u + "/prompter" + q)
    print("\nSur ce Mac : http://localhost:%d%s" % (PORT, q))
    if PIN:
        print("Code d'acces actif.")
    print("Arreter : Ctrl+C\n")
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        print("\nArret.")
    finally:
        if _save_timer is not None:
            _save_timer.cancel()
        save_now()
        server.server_close()


if __name__ == "__main__":
    main()
