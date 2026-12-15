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

EDITOR_HTML = r'''<!doctype html>
<html lang="fr">
<head>
<meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<title>Prompteur : poste maître</title>
<style>
  :root { --bg:#0e0e0d; --panel:#131312; --card:#181817; --line:#2c2c2a; --txt:#edebe6; --mut:#a3a6ad; --acc:#b23a1e; --ok:#1db954; --warn:#d9a04a; --bad:#e0583a; }
  * { box-sizing: border-box; }
  html, body { height: 100%; margin: 0; }
  body { background: var(--bg); color: var(--txt); font: 15px/1.4 -apple-system, BlinkMacSystemFont, "Segoe UI", Roboto, sans-serif; display: flex; flex-direction: column; }
  header { display: flex; align-items: center; flex-wrap: wrap; gap: 8px 12px; padding: 10px 16px; background: var(--panel); border-bottom: 1px solid var(--line); }
  h1 { font-size: 16px; margin: 0 6px 0 0; font-weight: 700; letter-spacing: .02em; }
  .pill { font-size: 12.5px; padding: 3px 10px; border-radius: 99px; background: var(--card); color: var(--mut); border: 1px solid var(--line); white-space: nowrap; }
  .pill.ok { color: var(--ok); border-color: rgba(29,185,84,.4); }
  .pill.bad { color: var(--bad); border-color: rgba(224,88,58,.45); }
  .grow { flex: 1; }
  .mut { color: var(--mut); font-size: 13px; }
  #urls a { color: var(--acc); font-size: 13px; margin-left: 10px; text-decoration: none; }
  #urls a:hover { text-decoration: underline; }
  main { flex: 1; display: flex; min-height: 0; }
  .edit { flex: 1; display: flex; flex-direction: column; min-width: 0; }
  textarea { flex: 1; resize: none; border: 0; outline: 0; padding: 22px 28px; background: var(--bg); color: var(--txt); font: 20px/1.55 -apple-system, BlinkMacSystemFont, "Segoe UI", Roboto, sans-serif; tab-size: 4; }
  .foot { display: flex; gap: 14px; align-items: center; padding: 7px 28px; border-top: 1px solid var(--line); background: var(--panel); font-size: 12.5px; color: var(--mut); }
  .foot b { color: var(--txt); font-weight: 600; }
  aside { width: 330px; padding: 14px; background: var(--panel); border-left: 1px solid var(--line); display: flex; flex-direction: column; gap: 12px; overflow-y: auto; }
  .card { background: var(--card); border: 1px solid var(--line); border-radius: 12px; padding: 12px; display: flex; flex-direction: column; gap: 11px; }
  .card h2 { margin: 0; font-size: 11.5px; font-weight: 650; text-transform: uppercase; letter-spacing: .09em; color: var(--mut); }
  button, select { font: inherit; color: var(--txt); background: #222221; border: 1px solid var(--line); border-radius: 10px; padding: 9px 12px; cursor: pointer; }
  button:hover, select:hover { background: #2c2c2b; }
  button:focus-visible, select:focus-visible, input:focus-visible { outline: 2px solid var(--acc); outline-offset: 2px; }
  button.big { font-size: 18px; font-weight: 700; padding: 15px; background: var(--acc); border-color: var(--acc); color: #fff; }
  button.big:hover { background: #c9452a; border-color: #c9452a; }
  button.big.on { background: var(--warn); border-color: var(--warn); }
  button.small { font-size: 13px; padding: 9px 8px; touch-action: none; user-select: none; }
  select:disabled { opacity: .55; cursor: default; }
  button.small.on { background: var(--acc); border-color: var(--acc); color: #fff; }
  .row2 { display: flex; gap: 8px; }
  .row2 > * { flex: 1; min-width: 0; }
  .pv { position: relative; width: 100%; aspect-ratio: 4 / 3; overflow: hidden; border-radius: 10px; background: #000; border: 1px solid var(--line); flex: none; }
  .pv iframe { position: absolute; left: 0; top: 0; width: 1024px; height: 768px; border: 0; transform-origin: 0 0; }
  .pv .cover { position: absolute; inset: 0; cursor: pointer; }
  label.rng { display: block; font-size: 13px; color: var(--mut); }
  label.rng b { float: right; color: var(--txt); font-weight: 600; }
  input[type=range] { width: 100%; margin: 8px 0 0; accent-color: var(--acc); }
  label.check { display: flex; align-items: center; gap: 10px; cursor: pointer; font-size: 14px; }
  label.check input { width: 17px; height: 17px; accent-color: var(--acc); }
  label.sel { display: flex; align-items: center; justify-content: space-between; gap: 10px; font-size: 13px; color: var(--mut); }
  label.sel select { padding: 6px 10px; }
  .time { display: flex; justify-content: space-between; font-size: 13px; color: var(--mut); font-variant-numeric: tabular-nums; }
  .time b { color: var(--txt); font-weight: 600; }
  details { font-size: 13px; color: var(--mut); }
  details summary { cursor: pointer; color: var(--txt); }
  details p { margin: 8px 0 0; }
  code { background: #222221; padding: 1px 5px; border-radius: 4px; font-size: 12px; color: var(--txt); }
  @media (max-width: 860px) { main { flex-direction: column; } aside { width: auto; border-left: 0; border-top: 1px solid var(--line); } textarea { min-height: 40vh; } }
</style>
</head>
<body>
<header>
  <h1>Prompteur</h1>
  <span id="status" class="pill">Connexion...</span>
  <span id="tabs" class="pill">Aucune tablette connectée</span>
  <span class="grow"></span>
  <span class="mut">Adresse de la tablette :</span><span id="urls"></span>
</header>
<main>
  <div class="edit">
    <textarea id="text" placeholder="Écris ou colle ton texte ici..." spellcheck="true"></textarea>
    <div class="foot">
      <span><b id="wc">0</b> mots</span>
      <span><b id="lc">0</b> lignes</span>
      <span>Durée à cette vitesse : <b id="dur">...</b></span>
      <span class="grow"></span>
      <span id="saved">Enregistré</span>
    </div>
  </div>
  <aside>
    <div class="card">
      <h2>Retour tablette</h2>
      <div class="pv" id="pvbox"><iframe id="pv" src="/prompter?preview=1" tabindex="-1"></iframe><div class="cover" id="pvcover" title="Clic : lecture/pause. Molette : défiler"></div></div>
      <button id="play" class="big">▶ Lecture</button>
      <div class="row2"><button id="up" class="small">▲ Reculer</button><button id="down" class="small">▼ Avancer</button></div>
      <label class="rng">Position <b id="posv">Ligne 1</b><input type="range" id="pos" min="0" max="1000" step="1" value="0"></label>
      <div class="time"><span>Reste <b id="rest">...</b></span><span>Total <b id="tot">...</b></span></div>
      <select id="sections" disabled><option>Aucune section</option></select>
      <div class="row2"><button id="gotoLine" class="small">Aller à la ligne du curseur</button><button id="reset" class="small">⏮ Début</button></div>
    </div>
    <div class="card">
      <h2>Affichage</h2>
      <label class="rng">Vitesse (mots par minute) <b id="speedv"></b><input type="range" id="speed" min="40" max="400" step="1"></label>
      <div class="row2" id="presets"></div>
      <div class="row2"><button id="brake" class="small">◀ Ralentir</button><button id="boost" class="small">Accélérer ▶</button></div>
      <label class="rng">Taille du texte <b id="sizev"></b><input type="range" id="size" min="24" max="200" step="2"></label>
      <label class="rng">Largeur du texte <b id="widthv"></b><input type="range" id="width" min="40" max="100" step="1"></label>
      <label class="rng">Ligne de lecture <b id="anchorv"></b><input type="range" id="anchor" min="10" max="60" step="1"></label>
      <label class="sel">Compte à rebours
        <select id="countdown"><option value="0">Aucun</option><option value="3">3 s</option><option value="5">5 s</option><option value="10">10 s</option></select>
      </label>
      <label class="check"><input type="checkbox" id="mh"> Miroir horizontal</label>
      <label class="check"><input type="checkbox" id="mv"> Miroir vertical</label>
      <label class="check"><input type="checkbox" id="fade"> Fondu en haut et en bas</label>
    </div>
    <details class="card">
      <summary>Raccourcis et écriture</summary>
      <p><code>Cmd</code>/<code>Ctrl</code>+<code>Entrée</code> ou <code>Espace</code> (hors du texte) : lecture/pause.</p>
      <p><code>↑</code>/<code>↓</code> : vitesse de 5 mots/min (avec <code>Maj</code> : 20). Dans le texte, ajouter <code>Alt</code>.</p>
      <p>Maintenir <code>→</code> accélère de 40 %, maintenir <code>←</code> ralentit de 40 % : la vitesse revient au relâchement.</p>
      <p><code>1</code> à <code>4</code> : vitesses mémorisées (<code>Maj</code> + chiffre pour mémoriser). <code>Début</code> : retour au début. <code>Page ↑</code>/<code>↓</code> : quatre lignes.</p>
      <p>Une ligne <code>[entre crochets]</code> s'affiche en jaune et plus petit : pour les indications.</p>
      <p>Une ligne <code>## Titre</code> devient une section : elle s'affiche en bleu sur la tablette et apparaît dans la liste ci-dessus.</p>
      <p>Aperçu : clic = lecture/pause, molette = défiler. Il reproduit la tablette, sans le miroir. La position et le temps restant viennent de la tablette connectée.</p>
    </details>
  </aside>
</main>
<script>
(function () {
  'use strict';
  var clientId = Math.random().toString(36).slice(2);
  var state = {};
  var $ = function (id) { return document.getElementById(id); };
  var ta = $('text'), playBtn = $('play');
  var pending = {}, timer = null, dragging = false;
  var online = false, sendError = false, tablets = 0, previewLen = 0;

  // ---------------------------------------------------------------- envoi
  function renderStatus() {
    var el = $('status');
    if (sendError) { el.textContent = "Erreur d'envoi"; el.className = 'pill bad'; }
    else if (online) { el.textContent = 'Connecté'; el.className = 'pill ok'; }
    else { el.textContent = 'Connexion perdue'; el.className = 'pill bad'; }
  }

  function flush() {
    timer = null;
    var body = pending;
    pending = {};
    body.from = clientId;
    fetch('/api/state', { method: 'POST', headers: { 'Content-Type': 'application/json' }, body: JSON.stringify(body) })
      .then(function (r) {
        if (!r.ok) throw new Error(String(r.status));
        $('saved').textContent = 'Enregistré';
        if (sendError) { sendError = false; renderStatus(); }
      })
      .catch(function () { sendError = true; renderStatus(); });
  }

  function queue(patch) {
    for (var k in patch) {
      if (k !== 'reset' && k !== 'seek' && k !== 'seekLine' && k !== 'nudge') state[k] = patch[k];
      if (k === 'nudge') pending.nudge = Math.max(-500, Math.min(500, (pending.nudge || 0) + patch.nudge));
      else pending[k] = patch[k];
    }
    if (patch.text !== undefined) $('saved').textContent = 'Envoi...';
    if (!timer) timer = setTimeout(flush, 80);
  }

  // ---------------------------------------------------------------- affichage
  function fmt(s) {
    s = Math.max(0, Math.round(s));
    var m = Math.floor(s / 60), r = s % 60;
    return m + ':' + (r < 10 ? '0' : '') + r;
  }

  // mots reellement dits : les sections (## ...) et les indications [...] ne comptent pas
  function spokenWords(text) {
    var n = 0;
    text.split('\n').forEach(function (l) {
      if (/^\s*##/.test(l) || /^\s*\[.*\]\s*$/.test(l)) return;
      var m = l.match(/\S+/g);
      if (m) n += m.length;
    });
    return n;
  }

  function updateInfo() {
    var lines = ta.value.split('\n').length;
    var words = (ta.value.trim().match(/\S+/g) || []).length;
    $('wc').textContent = words;
    $('lc').textContent = lines;
    $('posv').textContent = 'Ligne ' + Math.min((state.line || 0) + 1, lines) + ' / ' + lines;
    // longueur de defilement : celle de la tablette si elle est la, sinon celle de l'apercu
    var spoken = spokenWords(ta.value);
    if (spoken > 0) {
      var total = spoken / (state.speed || 150) * 60;
      $('tot').textContent = fmt(total);
      $('dur').textContent = fmt(total);
      $('rest').textContent = fmt((1 - (state.progress || 0)) * total);
    } else {
      $("tot").textContent = $("dur").textContent = $("rest").textContent = "...";
    }
  }

  function applyUI(d) {
    if ('text' in d && ta.value !== d.text) {
      var focused = document.activeElement === ta;
      var s = ta.selectionStart, e = ta.selectionEnd;
      ta.value = d.text;
      if (focused) ta.setSelectionRange(Math.min(s, d.text.length), Math.min(e, d.text.length));
    }
    if ('text' in d) rebuildSections();
    if ('playing' in d) {
      playBtn.textContent = d.playing ? '⏸ Pause' : '▶ Lecture';
      playBtn.classList.toggle('on', d.playing);
    }
    if ('speed' in d) { $('speed').value = d.speed; $('speedv').textContent = d.speed; }
    if ('fontSize' in d) { $('size').value = d.fontSize; $('sizev').textContent = d.fontSize; }
    if ('width' in d) { $('width').value = d.width; $('widthv').textContent = d.width + ' %'; }
    if ('anchor' in d) { $('anchor').value = d.anchor; $('anchorv').textContent = d.anchor + ' %'; }
    if ('countdown' in d) $('countdown').value = String(d.countdown);
    if ('mirrorH' in d) $('mh').checked = d.mirrorH;
    if ('mirrorV' in d) $('mv').checked = d.mirrorV;
    if ('fade' in d) $('fade').checked = d.fade;
    if ('progress' in d && !dragging) $('pos').value = Math.round(d.progress * 1000);
    updateInfo();
  }

  // ---------------------------------------------------------------- sections (## Titre)
  var secTimer = null;
  function rebuildSections() {
    clearTimeout(secTimer);
    secTimer = setTimeout(function () {
      var sel = $('sections'), found = [];
      ta.value.split('\n').forEach(function (l, i) {
        var m = /^\s*##\s*(.+?)\s*$/.exec(l);
        if (m) found.push([i, m[1]]);
      });
      sel.textContent = '';
      var first = document.createElement('option');
      first.textContent = found.length ? 'Aller à une section...' : 'Aucune section (## Titre)';
      sel.appendChild(first);
      found.forEach(function (f) {
        var o = document.createElement('option');
        o.value = String(f[0]);
        o.textContent = f[1];
        sel.appendChild(o);
      });
      sel.disabled = !found.length;
    }, 200);
  }

  // ---------------------------------------------------------------- commandes
  ta.addEventListener('input', function () { queue({ text: ta.value }); rebuildSections(); updateInfo(); });
  playBtn.onclick = function () { queue({ playing: !state.playing }); applyUI({ playing: state.playing }); };
  $('reset').onclick = function () { queue({ reset: true }); };

  var posEl = $('pos');
  posEl.addEventListener('pointerdown', function () { dragging = true; });
  window.addEventListener('pointerup', function () { dragging = false; });
  window.addEventListener('pointercancel', function () { dragging = false; });
  posEl.oninput = function () { queue({ seek: +posEl.value / 1000 }); };

  function holdButton(el, dir) {
    var t1 = null, t2 = null;
    function stop() { clearTimeout(t1); clearInterval(t2); t1 = t2 = null; }
    el.addEventListener('pointerdown', function (e) {
      e.preventDefault();
      queue({ nudge: dir });
      t1 = setTimeout(function () { t2 = setInterval(function () { queue({ nudge: dir * 0.4 }); }, 50); }, 350);
    });
    ['pointerup', 'pointerleave', 'pointercancel'].forEach(function (n) { el.addEventListener(n, stop); });
  }
  holdButton($('up'), -1);
  holdButton($('down'), 1);

  $('gotoLine').onclick = function () {
    queue({ seekLine: ta.value.substr(0, ta.selectionStart).split('\n').length - 1 });
  };
  $('sections').onchange = function () {
    if (this.value !== '' && this.selectedIndex > 0) queue({ seekLine: +this.value });
    this.selectedIndex = 0;
    this.blur();
  };

  $('speed').oninput = function () { var v = +this.value; $('speedv').textContent = v; queue({ speed: v }); updateInfo(); };

  // vitesses memorisees : clic = rappel, appui long ou Maj + clic = memoriser la vitesse actuelle
  var presets = [110, 140, 170, 210];
  try { var sp = JSON.parse(localStorage.getItem('prompteur.presets') || 'null'); if (Array.isArray(sp) && sp.length === 4) presets = sp; } catch (_) {}
  function setSpeed(v) { v = Math.max(40, Math.min(400, Math.round(v))); applyUI({ speed: v }); queue({ speed: v }); }
  function storePreset(i) {
    presets[i] = state.speed || 150;
    try { localStorage.setItem('prompteur.presets', JSON.stringify(presets)); } catch (_) {}
    $('presets').children[i].textContent = presets[i];
  }
  presets.forEach(function (v, i) {
    var b = document.createElement('button');
    b.className = 'small';
    b.textContent = v;
    b.title = 'Clic : rappeler. Appui long ou Maj + clic : memoriser la vitesse actuelle.';
    var t = null, long = false;
    b.addEventListener('pointerdown', function () { long = false; t = setTimeout(function () { long = true; storePreset(i); }, 600); });
    ['pointerup', 'pointerleave', 'pointercancel'].forEach(function (n) { b.addEventListener(n, function () { clearTimeout(t); }); });
    b.addEventListener('click', function (e) { if (long) return; if (e.shiftKey) storePreset(i); else setSpeed(presets[i]); });
    $('presets').appendChild(b);
  });

  // acceleration ou frein momentane : on maintient, la vitesse revient au relachement
  var boostVal = 1;
  function setBoost(b) {
    if (b === boostVal) return;
    boostVal = b;
    queue({ boost: b });
    $('boost').classList.toggle('on', b > 1);
    $('brake').classList.toggle('on', b < 1);
  }
  [['boost', 1.4], ['brake', 0.6]].forEach(function (x) {
    var el = $(x[0]);
    el.addEventListener('pointerdown', function (e) { e.preventDefault(); setBoost(x[1]); });
    ['pointerup', 'pointerleave', 'pointercancel'].forEach(function (n) { el.addEventListener(n, function () { setBoost(1); }); });
  });
  window.addEventListener('blur', function () { setBoost(1); });
  $('size').oninput = function () { var v = +this.value; $('sizev').textContent = v; queue({ fontSize: v }); updateInfo(); };
  $('width').oninput = function () { var v = +this.value; $('widthv').textContent = v + ' %'; queue({ width: v }); };
  $('anchor').oninput = function () { var v = +this.value; $('anchorv').textContent = v + ' %'; queue({ anchor: v }); };
  $('countdown').onchange = function () { queue({ countdown: +this.value }); this.blur(); };
  $('mh').onchange = function () { queue({ mirrorH: this.checked }); };
  $('mv').onchange = function () { queue({ mirrorV: this.checked }); };
  $('fade').onchange = function () { queue({ fade: this.checked }); };

  // les boutons rendent le focus : la barre d'espace reste disponible pour lecture/pause
  document.querySelector('aside').addEventListener('click', function (e) {
    if (e.target.tagName === 'BUTTON') e.target.blur();
  });

  // ---------------------------------------------------------------- apercu de la tablette
  var pvbox = $('pvbox'), pv = $('pv');
  function fitPreview() { pv.style.transform = 'scale(' + (pvbox.clientWidth / 1024) + ')'; }
  fitPreview();
  window.addEventListener('resize', fitPreview);
  $('pvcover').onclick = function () { playBtn.click(); };
  $('pvcover').addEventListener('wheel', function (e) {
    e.preventDefault();
    queue({ nudge: e.deltaY / 50 });
  }, { passive: false });
  window.addEventListener('message', function (e) {
    if (e.origin !== location.origin || !e.data || e.data.prompteur !== 'metrics') return;
    previewLen = +e.data.scrollLen || 0;
    updateInfo();
  });

  // ---------------------------------------------------------------- clavier
  function changeSpeed(delta) { setSpeed((state.speed || 150) + delta); }
  function typingTarget(t) {
    if (!t || !t.tagName) return false;
    if (t.tagName === 'TEXTAREA') return true;
    if (t.tagName === 'INPUT') return ['range', 'checkbox', 'button'].indexOf(t.type) === -1;
    return false;
  }
  document.addEventListener('keydown', function (e) {
    if (e.target && e.target.tagName === 'SELECT') return;
    if ((e.metaKey || e.ctrlKey) && e.key === 'Enter') { e.preventDefault(); playBtn.click(); return; }
    if (e.metaKey || e.ctrlKey) return;
    var typing = typingTarget(e.target);
    if (typing && !e.altKey) return;
    var step = e.shiftKey ? 20 : 5;
    if (e.key === 'ArrowUp') { e.preventDefault(); changeSpeed(step); }
    else if (e.key === 'ArrowDown') { e.preventDefault(); changeSpeed(-step); }
    else if (e.key === 'ArrowRight') { e.preventDefault(); setBoost(1.4); }
    else if (e.key === 'ArrowLeft') { e.preventDefault(); setBoost(0.6); }
    else if (e.key === 'Home' && (e.altKey || !typing)) { e.preventDefault(); queue({ reset: true }); }
    else if (!typing) {
      if (e.code === 'Space') { e.preventDefault(); if (!e.repeat) playBtn.click(); }
      else if (e.key === 'PageUp') { e.preventDefault(); queue({ nudge: -4 }); }
      else if (e.key === 'PageDown') { e.preventDefault(); queue({ nudge: 4 }); }
      else if (/^Digit[1-4]$/.test(e.code)) {
        e.preventDefault();
        var i = +e.code.slice(5) - 1;
        if (e.shiftKey) storePreset(i); else setSpeed(presets[i]);
      }
    }
  });
  document.addEventListener('keyup', function (e) { if (e.key === 'ArrowRight' || e.key === 'ArrowLeft') setBoost(1); });

  // ---------------------------------------------------------------- temps reel
  var es = new EventSource('/events?role=editor');
  es.onopen = function () { online = true; renderStatus(); };
  es.onerror = function () { online = false; renderStatus(); };
  es.addEventListener('state', function (ev) {
    var d = JSON.parse(ev.data);
    if (d.from === clientId) return;
    for (var k in d) state[k] = d[k];
    applyUI(d);
  });
  es.addEventListener('presence', function (ev) {
    tablets = JSON.parse(ev.data).prompters;
    var el = $('tabs');
    if (tablets > 0) {
      el.textContent = tablets + (tablets > 1 ? ' tablettes connectées' : ' tablette connectée');
      el.className = 'pill ok';
    } else {
      el.textContent = 'Aucune tablette connectée';
      el.className = 'pill';
    }
    updateInfo();
  });

  fetch('/api/info').then(function (r) { return r.json(); }).then(function (info) {
    var box = $('urls');
    (info.prompter || []).forEach(function (u) {
      var a = document.createElement('a');
      a.href = u;
      a.target = '_blank';
      a.rel = 'noopener';
      a.textContent = u.replace(/\?pin=.*/, '');
      box.appendChild(a);
    });
  }).catch(function () {});
})();
</script>
</body>
</html>
'''

PROMPTER_HTML = r'''<!doctype html>
<html lang="fr">
<head>
<meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1, maximum-scale=1, user-scalable=no, viewport-fit=cover">
<meta name="apple-mobile-web-app-capable" content="yes">
<meta name="mobile-web-app-capable" content="yes">
<meta name="apple-mobile-web-app-status-bar-style" content="black">
<title>Prompteur</title>
<style>
  :root { --fs: 72px; }
  * { box-sizing: border-box; }
  html, body { margin: 0; height: 100%; background: #000; overflow: hidden; overscroll-behavior: none; -webkit-user-select: none; user-select: none; -webkit-touch-callout: none; -webkit-tap-highlight-color: transparent; }
  #stage { position: fixed; inset: 0; overflow: hidden; touch-action: none; background: #000; }
  #stage.fade { -webkit-mask-image: linear-gradient(to bottom, transparent 0, #000 9%, #000 91%, transparent 100%); mask-image: linear-gradient(to bottom, transparent 0, #000 9%, #000 91%, transparent 100%); }
  #stage.mh { transform: scaleX(-1); }
  #stage.mv { transform: scaleY(-1); }
  #stage.mh.mv { transform: scale(-1, -1); }
  #scroller { position: absolute; left: 0; right: 0; top: 0; will-change: transform; }
  #text { margin: 0 auto; color: #fff; font-family: -apple-system, "Helvetica Neue", Arial, sans-serif; font-weight: 600; line-height: 1.35; font-size: var(--fs); }
  .l { white-space: pre-wrap; overflow-wrap: break-word; min-height: 1.35em; }
  .cue { color: #e0583a; font-size: 0.55em; font-weight: 500; line-height: 2.454545; }
  .sec { color: #a3a6ad; font-size: 0.5em; font-weight: 700; text-transform: uppercase; letter-spacing: 0.14em; line-height: 2.7; }
  #band { position: absolute; left: 0; right: 0; top: 35vh; height: calc(var(--fs) * 1.35); background: rgba(255, 255, 255, 0.07); pointer-events: none; }
  #band::before, #band::after { content: ''; position: absolute; top: 50%; margin-top: -14px; border: 14px solid transparent; }
  #band::before { left: 0; border-left-color: #e0583a; }
  #band::after { right: 0; border-right-color: #e0583a; }
  #cd { position: absolute; left: 50%; top: 50%; transform: translate(-50%, -50%); font: 700 34vmin/1 -apple-system, "Helvetica Neue", Arial, sans-serif; color: #fff; text-shadow: 0 0 40px rgba(0, 0, 0, 0.9); opacity: 0; transition: opacity 0.12s; pointer-events: none; }
  #cd.show { opacity: 0.92; }
  #gear { position: fixed; top: 10px; right: 10px; width: 46px; height: 46px; border-radius: 50%; border: 0; background: rgba(255, 255, 255, 0.12); color: #fff; font-size: 24px; opacity: 0.35; z-index: 10; }
  #panel { position: fixed; top: 64px; right: 10px; width: 280px; padding: 12px; border-radius: 14px; background: rgba(19, 19, 18, 0.97); color: #eee; font: 15px/1.3 -apple-system, "Helvetica Neue", Arial, sans-serif; z-index: 10; display: none; }
  #panel.open { display: block; }
  #panel .row { display: flex; align-items: center; gap: 8px; margin-bottom: 10px; }
  #panel .row:last-child { margin-bottom: 0; }
  #panel .row span { flex: 1; }
  #panel .row b { min-width: 38px; text-align: center; }
  #panel button { font: inherit; color: #fff; background: #2c2c2b; border: 0; border-radius: 9px; padding: 9px 12px; }
  #panel .row button.w { flex: 1; }
  #toast { position: fixed; top: 14px; left: 50%; transform: translateX(-50%); padding: 8px 18px; border-radius: 99px; background: rgba(255, 255, 255, 0.16); color: #fff; font: 600 18px -apple-system, "Helvetica Neue", Arial, sans-serif; opacity: 0; transition: opacity 0.25s; pointer-events: none; z-index: 10; }
  #toast.show { opacity: 1; }
  #dot { position: fixed; left: 10px; bottom: 10px; width: 10px; height: 10px; border-radius: 50%; background: #e33; opacity: 0.6; z-index: 10; }
  #dot.ok { background: #1db954; }
  .preview #gear, .preview #panel, .preview #toast, .preview #dot { display: none; }
</style>
</head>
<body>
<div id="stage">
  <div id="scroller"><div id="text"></div></div>
  <div id="band"></div>
  <div id="cd"></div>
</div>
<button id="gear" aria-label="Réglages">⚙</button>
<div id="panel">
  <div class="row"><span>Mots/min</span><button data-a="spd-">−</button><b id="spdv"></b><button data-a="spd+">+</button></div>
  <div class="row"><span>Taille</span><button data-a="fs-">−</button><b id="fsv"></b><button data-a="fs+">+</button></div>
  <div class="row"><span>Ligne de lecture</span><button data-a="anc-">−</button><b id="ancv"></b><button data-a="anc+">+</button></div>
  <div class="row"><button class="w" data-a="mh">Miroir ↔</button><button class="w" data-a="mv">Miroir ↕</button></div>
  <div class="row"><button class="w" data-a="reset">⏮ Début</button><button class="w" id="fsbtn" data-a="full">Plein écran</button></div>
</div>
<div id="toast">Connexion...</div>
<div id="dot"></div>
<script>
(function () {
  'use strict';
  var clientId = Math.random().toString(36).slice(2);
  var $ = function (id) { return document.getElementById(id); };
  var stage = $('stage'), scroller = $('scroller'), box = $('text'), band = $('band'), cd = $('cd'), toast = $('toast');
  var PREVIEW = location.search.indexOf('preview=1') !== -1;
  var state = null, pos = 0, maxPos = 0, last = 0, toastTimer = null, padTop = 0;
  var ready = false, repTimer = null, lastRep = 0, lastRatio = -1, lastLen = -1;
  var cdEnd = 0, prevPlaying = false;
  var words = 0, vel = 0; // mots dits dans le texte ; vitesse reelle lissee (mots par minute)
  var LAYOUT_KEYS = ['text', 'fontSize', 'width', 'mirrorH', 'mirrorV', 'anchor', 'fade'];
  if (PREVIEW) document.body.className = 'preview';

  // ---------------------------------------------------------------- echanges avec le serveur
  function post(patch) {
    if (PREVIEW) return;
    var body = Object.assign({}, patch, { from: clientId });
    fetch('/api/state', { method: 'POST', headers: { 'Content-Type': 'application/json' }, body: JSON.stringify(body) }).catch(function () {});
  }

  function set(patch) {
    for (var k in patch) state[k] = patch[k];
    post(patch);
    onChange(patch);
  }

  function showToast(msg) {
    if (PREVIEW) return;
    toast.textContent = msg;
    toast.classList.add('show');
    clearTimeout(toastTimer);
    toastTimer = setTimeout(function () { toast.classList.remove('show'); }, 900);
  }

  // ---------------------------------------------------------------- texte et mise en page
  function countWords(text) {
    var n = 0;
    text.split(/\r?\n/).forEach(function (l) {
      if (/^\s*##/.test(l) || /^\s*\[.*\]\s*$/.test(l)) return;
      var m = l.match(/\S+/g);
      if (m) n += m.length;
    });
    return n;
  }

  function renderText() {
    words = countWords(state.text);
    box.textContent = '';
    var frag = document.createDocumentFragment();
    state.text.split(/\r?\n/).forEach(function (line) {
      var div = document.createElement('div');
      var sec = /^\s*##\s*(.*?)\s*$/.exec(line);
      if (sec) {
        div.className = 'l sec';
        div.textContent = sec[1];
      } else {
        div.className = /^\s*\[.*\]\s*$/.test(line) ? 'l cue' : 'l';
        div.textContent = line;
      }
      frag.appendChild(div);
    });
    box.appendChild(frag);
  }

  function draw() {
    scroller.style.transform = 'translate3d(0,' + (-pos) + 'px,0)';
    report();
  }

  function layout(keepRatio) {
    var ratio = maxPos > 0 ? pos / maxPos : 0;
    stage.className = (PREVIEW ? '' : (state.mirrorH ? 'mh ' : '') + (state.mirrorV ? 'mv ' : '')) + (state.fade ? 'fade' : '');
    document.documentElement.style.setProperty('--fs', state.fontSize + 'px');
    var H = stage.clientHeight;
    padTop = Math.round(H * state.anchor / 100);
    box.style.width = state.width + '%';
    box.style.paddingTop = padTop + 'px';
    box.style.paddingBottom = (H - padTop) + 'px';
    band.style.top = padTop + 'px';
    maxPos = Math.max(0, scroller.offsetHeight - H);
    pos = keepRatio ? ratio * maxPos : Math.min(pos, maxPos);
    draw();
    $('spdv').textContent = state.speed;
    $('fsv').textContent = state.fontSize;
    $('ancv').textContent = state.anchor + ' %';
    if (PREVIEW && window.parent !== window) window.parent.postMessage({ prompteur: 'metrics', scrollLen: Math.round(maxPos) }, location.origin);
  }

  function clampPos() {
    if (pos < 0) pos = 0;
    if (pos > maxPos) pos = maxPos;
  }

  // ligne affichee au niveau de la bande de lecture
  function currentLine() {
    var kids = box.children, target = pos + padTop + 1, lo = 0, hi = kids.length - 1;
    while (lo < hi) {
      var mid = (lo + hi + 1) >> 1;
      if (kids[mid].offsetTop <= target) lo = mid; else hi = mid - 1;
    }
    return lo;
  }

  // remonte la position et la longueur du texte au serveur (4 fois par seconde au plus)
  function report() {
    if (PREVIEW || !ready || !state) return;
    var ratio = maxPos > 0 ? pos / maxPos : 0;
    if (Math.abs(ratio - lastRatio) < 0.0005 && Math.round(maxPos) === lastLen) return;
    var now = Date.now();
    if (now - lastRep < 250) {
      if (!repTimer) repTimer = setTimeout(function () { repTimer = null; report(); }, 250 - (now - lastRep));
      return;
    }
    lastRep = now;
    lastRatio = ratio;
    lastLen = Math.round(maxPos);
    post({ progress: ratio, line: currentLine(), scrollLen: lastLen });
  }

  // ---------------------------------------------------------------- compte a rebours
  function beginCountdown() {
    if (state.countdown > 0) cdEnd = performance.now() + state.countdown * 1000;
  }

  function onChange(d) {
    if ('text' in d) renderText();
    var relayout = false;
    for (var i = 0; i < LAYOUT_KEYS.length; i++) if (LAYOUT_KEYS[i] in d) relayout = true;
    if (relayout) layout('fontSize' in d || 'width' in d);
    if ('speed' in d) $('spdv').textContent = state.speed;
    if ('playing' in d) {
      if (state.playing && !prevPlaying) { beginCountdown(); vel = 0; }
      if (!state.playing) { cdEnd = 0; vel = 0; cd.classList.remove('show'); }
      prevPlaying = state.playing;
      showToast(state.playing ? (cdEnd ? '▶ Départ' : '▶ Lecture') : '⏸ Pause');
    }
  }

  // ---------------------------------------------------------------- synchro serveur
  var es = new EventSource('/events?role=' + (PREVIEW ? 'preview' : 'prompter'));
  es.onopen = function () { $('dot').classList.add('ok'); };
  es.onerror = function () { $('dot').classList.remove('ok'); };
  es.addEventListener('state', function (ev) {
    var d = JSON.parse(ev.data);
    if (d.from === clientId) return;
    if (!state) {
      state = d;
      prevPlaying = !!state.playing;
      renderText();
      layout(false);
      pos = (state.progress || 0) * maxPos;
      clampPos();
      ready = true;
      draw();
      toast.classList.remove('show');
      last = performance.now();
      requestAnimationFrame(tick);
      return;
    }
    var reset = 'resetId' in d && d.resetId !== state.resetId;
    var textSame = 'text' in d && d.text === state.text;
    for (var k in d) state[k] = d[k];
    if (textSame) delete d.text;
    if (reset) { pos = 0; draw(); showToast('⏮ Début'); }
    onChange(d);
    var moved = false;
    if ('seek' in d) { pos = d.seek * maxPos; moved = true; }
    if ('seekLine' in d) {
      var el = box.children[Math.min(d.seekLine, box.children.length - 1)];
      if (el) pos = el.offsetTop - padTop;
      moved = true;
    }
    if ('nudge' in d) { pos += d.nudge * state.fontSize * 1.35; moved = true; }
    if (PREVIEW && 'progress' in d) { pos = d.progress * maxPos; moved = true; }
    if (moved) { clampPos(); draw(); }
  });

  // ---------------------------------------------------------------- defilement
  function tick(t) {
    var dt = Math.min(0.1, (t - last) / 1000);
    last = t;
    if (state) {
      if (cdEnd) {
        if (t < cdEnd) {
          var n = String(Math.ceil((cdEnd - t) / 1000));
          if (cd.textContent !== n) cd.textContent = n;
          cd.classList.add('show');
        } else {
          cdEnd = 0;
          cd.classList.remove('show');
        }
      } else if (state.playing) {
        if (maxPos > 0 && words > 0) {
          // la vitesse demandee est en mots par minute ; la vitesse reelle la rejoint en douceur
          vel += (state.speed * (state.boost || 1) - vel) * (1 - Math.exp(-dt / 0.35));
          pos += (vel / 60 / words) * maxPos * dt;
          if (pos >= maxPos) {
            pos = maxPos;
            if (!PREVIEW) set({ playing: false });
          }
          draw();
        } else if (!PREVIEW) {
          set({ playing: false });
        }
      }
    }
    requestAnimationFrame(tick);
  }

  // ---------------------------------------------------------------- tactile : tap = lecture/pause, glisser = defilement manuel
  var down = null;
  stage.addEventListener('pointerdown', function (e) {
    if (!state || PREVIEW) return;
    keepAwake();
    down = { sy: e.clientY, y: e.clientY, moved: false };
    try { stage.setPointerCapture(e.pointerId); } catch (_) {}
  });
  stage.addEventListener('pointermove', function (e) {
    if (!down) return;
    if (!down.moved && Math.abs(e.clientY - down.sy) < 8) return;
    down.moved = true;
    var dy = e.clientY - down.y;
    down.y = e.clientY;
    pos += state.mirrorV ? dy : -dy;
    clampPos();
    draw();
  });
  stage.addEventListener('pointerup', function () {
    if (down && !down.moved && state) set({ playing: !state.playing });
    down = null;
  });
  stage.addEventListener('pointercancel', function () { down = null; });
  stage.addEventListener('wheel', function (e) {
    if (PREVIEW) return;
    e.preventDefault();
    pos += e.deltaY;
    clampPos();
    draw();
  }, { passive: false });

  // ---------------------------------------------------------------- clavier (utile pour tester sur un ordinateur)
  document.addEventListener('keydown', function (e) {
    if (!state || PREVIEW) return;
    if (e.code === 'Space') { e.preventDefault(); set({ playing: !state.playing }); }
    else if (e.key === 'ArrowUp') set({ speed: Math.min(400, state.speed + 5) });
    else if (e.key === 'ArrowDown') set({ speed: Math.max(40, state.speed - 5) });
    else if (e.key === 'Home') action('reset');
  });

  // ---------------------------------------------------------------- panneau de reglages
  function action(a) {
    if (!state) return;
    if (a === 'spd+') set({ speed: Math.min(400, state.speed + 5) });
    else if (a === 'spd-') set({ speed: Math.max(40, state.speed - 5) });
    else if (a === 'fs+') set({ fontSize: Math.min(300, state.fontSize + 4) });
    else if (a === 'fs-') set({ fontSize: Math.max(20, state.fontSize - 4) });
    else if (a === 'anc+') set({ anchor: Math.min(60, state.anchor + 5) });
    else if (a === 'anc-') set({ anchor: Math.max(10, state.anchor - 5) });
    else if (a === 'mh') set({ mirrorH: !state.mirrorH });
    else if (a === 'mv') set({ mirrorV: !state.mirrorV });
    else if (a === 'reset') { pos = 0; draw(); post({ reset: true }); showToast('⏮ Début'); }
    else if (a === 'full') toggleFullscreen();
  }

  var root = document.documentElement;
  var reqFs = root.requestFullscreen || root.webkitRequestFullscreen;
  if (!reqFs) $('fsbtn').style.display = 'none';
  function toggleFullscreen() {
    if (document.fullscreenElement || document.webkitFullscreenElement) {
      (document.exitFullscreen || document.webkitExitFullscreen).call(document);
    } else if (reqFs) {
      reqFs.call(root);
    }
  }

  $('gear').addEventListener('click', function () { $('panel').classList.toggle('open'); });
  $('panel').addEventListener('click', function (e) {
    var a = e.target.getAttribute && e.target.getAttribute('data-a');
    if (a) action(a);
  });

  window.addEventListener('resize', function () { if (state) layout(true); });

  // ---------------------------------------------------------------- ecran qui reste allume (si le navigateur le permet)
  function keepAwake() {
    if (PREVIEW || !('wakeLock' in navigator)) return;
    navigator.wakeLock.request('screen').catch(function () {});
  }
  document.addEventListener('visibilitychange', function () { if (!document.hidden) keepAwake(); });
})();
</script>
</body>
</html>
'''

LOGIN_HTML = r'''<!doctype html>
<html lang="fr"><head><meta charset="utf-8"><meta name="viewport" content="width=device-width, initial-scale=1">
<title>Prompteur : code</title>
<style>
body{margin:0;min-height:100vh;display:flex;align-items:center;justify-content:center;background:#0e0e0d;color:#edebe6;font:16px -apple-system,BlinkMacSystemFont,"Segoe UI",Roboto,sans-serif}
form{display:flex;flex-direction:column;gap:12px;width:260px}
input,button{font:inherit;padding:12px;border-radius:10px;border:1px solid #2c2c2a;background:#181817;color:#edebe6}
button{background:#b23a1e;border-color:#b23a1e;color:#fff;font-weight:650}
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
