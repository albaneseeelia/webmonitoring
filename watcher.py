#!/usr/bin/env python3
"""WebWatch — controlla le pagine elencate in sites.yml e avvisa su Telegram quando cambiano.

Gira su GitHub Actions ogni pochi minuti. Non serve nessun database: le "foto" delle pagine
vengono salvate nella cartella data/ del repository stesso.
"""
import difflib
import hashlib
import json
import os
import re
import sys
from datetime import datetime, timezone
from html import escape
from pathlib import Path
from urllib.parse import unquote, urljoin, urlparse

import requests
import yaml
from bs4 import BeautifulSoup, NavigableString

ROOT = Path(__file__).resolve().parent
SITES_FILE = ROOT / "sites.yml"
DATA = ROOT / "data"
SNAP_DIR = DATA / "snapshots"
HIST_DIR = DATA / "history"
STATUS_FILE = DATA / "status.json"
STATE_FILE = DATA / "state.json"

TOKEN = os.environ.get("TELEGRAM_TOKEN", "").strip()
REPO = os.environ.get("GITHUB_REPOSITORY", "")  # es. "mario/webwatch"
UA = ("Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
      "(KHTML, like Gecko) Chrome/131.0 Safari/537.36")
MAX_HISTORY = 30          # quanti cambiamenti tenere per sito
ERRORS_BEFORE_ALERT = 3   # avvisa solo se il sito non risponde per 3 controlli di fila
MAX_LINES_IN_MSG = 10

BLOCK_TAGS = ["p", "div", "section", "article", "header", "footer", "main", "aside", "nav",
              "li", "ul", "ol", "dl", "dt", "dd", "tr", "td", "th", "table", "thead", "tbody",
              "h1", "h2", "h3", "h4", "h5", "h6", "blockquote", "pre", "form", "fieldset",
              "details", "summary", "figure", "figcaption", "label", "option", "hr"]
DOC_EXT = (".pdf", ".doc", ".docx", ".xls", ".xlsx", ".odt", ".ods", ".zip", ".rtf", ".p7m", ".ppt", ".pptx")

SITES_HEADER = """\
# Pagine da tenere d'occhio.
# Il modo più comodo per aggiungerne una è scrivere al bot Telegram:  /add https://indirizzo  Nome
# Puoi anche modificare questo file a mano. Per ogni pagina:
#   url:      l'indirizzo (obbligatorio)
#   name:     un nome leggibile
#   selector: (facoltativo) controlla solo una parte della pagina, es. "#content" o ".bandi"
#   ignore:   (facoltativo) righe da ignorare, es. ["Ultimo aggiornamento", "visite"]
#   js: true  (facoltativo) solo per siti che caricano il contenuto con JavaScript
"""


# ---------------------------------------------------------------- utilità

def now():
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


def load_json(path, default):
    try:
        return json.loads(path.read_text(encoding="utf-8"))
    except (FileNotFoundError, json.JSONDecodeError):
        return default


def save_json(path, obj):
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(obj, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")


def site_id(url):
    return hashlib.sha1(url.strip().encode()).hexdigest()[:10]


def dashboard_url():
    if "/" not in REPO:
        return ""
    owner, name = REPO.split("/", 1)
    return f"https://{owner.lower()}.github.io/{name}/"


def load_sites():
    if not SITES_FILE.exists():
        return []
    raw = yaml.safe_load(SITES_FILE.read_text(encoding="utf-8")) or {}
    out = []
    for s in raw.get("sites") or []:
        if isinstance(s, str):
            s = {"url": s}
        if not isinstance(s, dict) or not s.get("url"):
            continue
        s["url"] = str(s["url"]).strip()
        s.setdefault("name", urlparse(s["url"]).netloc or s["url"])
        s["id"] = site_id(s["url"])
        out.append(s)
    return out


def save_sites(sites):
    clean = [{k: v for k, v in s.items() if k != "id"} for s in sites]
    body = yaml.safe_dump({"sites": clean}, allow_unicode=True, sort_keys=False, width=200)
    SITES_FILE.write_text(SITES_HEADER + "\n" + body, encoding="utf-8")


# ---------------------------------------------------------------- Telegram

SENT = []       # esito degli ultimi invii (solo chat e ok/errore), per diagnosi
TG_ERRORS = []  # errori di Telegram di questo giro, salvati in state.json per capire i problemi


def tg(method, **params):
    if not TOKEN:
        return None
    try:
        r = requests.post(f"https://api.telegram.org/bot{TOKEN}/{method}", json=params, timeout=30)
        res = r.json()
        if not res.get("ok"):
            err = f"{method}: {res.get('error_code')} {res.get('description')}"
            print(f"[telegram] {err}", file=sys.stderr)
            TG_ERRORS.append(err[:300])
        return res
    except Exception as e:  # rete instabile: non deve bloccare i controlli
        print(f"[telegram] {method} fallito: {e}", file=sys.stderr)
        TG_ERRORS.append(f"{method}: {e.__class__.__name__} {str(e)[:200]}")
        return None


# Pulsanti fissi sotto il campo di scrittura
BUTTONS = {"📋 Elenco": "/list", "🔄 Controlla ora": "/check", "🌐 Pannello": "/panel", "❓ Aiuto": "/help"}
KEYBOARD = {"keyboard": [[{"text": "📋 Elenco"}, {"text": "🔄 Controlla ora"}],
                         [{"text": "🌐 Pannello"}, {"text": "❓ Aiuto"}]],
            "is_persistent": True, "resize_keyboard": True,
            "input_field_placeholder": "Usa i pulsanti qui sotto"}
KEYBOARD_VERSION = 0  # 0 = nessun pulsante fisso


def send(chat_id, text, keyboard=False):
    if len(text) > 4000:
        text = text[:3990] + "\n…"
    params = dict(chat_id=chat_id, text=text, parse_mode="HTML", disable_web_page_preview=True)
    if keyboard:
        params["reply_markup"] = KEYBOARD
    res = tg("sendMessage", **params)
    SENT.append({"time": now(), "chat": chat_id, "ok": bool(res and res.get("ok"))})
    return res


def broadcast(state, text):
    if not TOKEN:
        print("[notifica]", re.sub(r"<[^>]+>", "", text))
        return
    for chat in list(state["chats"]):
        res = send(chat, text)
        # 403 = il bot è stato bloccato o tolto dal gruppo: smetto di scrivere lì
        if res and not res.get("ok") and res.get("error_code") == 403:
            state["chats"].remove(chat)


ONLY_MENU = (
    "Uso solo i comandi del menu 🙂\n\n"
    "📋 <b>Elenco</b> – pagine controllate\n"
    "🔄 <b>Controlla ora</b> – controllo immediato\n"
    "➕ <b>/add</b> <i>link</i> – aggiungi una pagina\n"
    "❓ <b>Aiuto</b> – tutti i comandi"
)
MEDIA_KEYS = ("voice", "audio", "photo", "document", "video", "video_note", "sticker",
              "animation", "contact", "location", "venue", "poll", "dice")

HELP = (
    "<b>Comandi</b>\n"
    "/add <i>link</i> <i>nome</i> — aggiungi una pagina da controllare\n"
    "/list — elenco delle pagine\n"
    "/remove <i>numero</i> — smetti di controllare una pagina\n"
    "/check — controlla subito tutte le pagine\n"
    "/stop — non ricevere più notifiche in questa chat\n"
    "/start — ricevi le notifiche in questa chat\n"
    "/help — mostra questa legenda\n\n"
    "<i>Esempio:</i> /add https://www.sito.it/pagina Nome della pagina\n"
    "<i>Le pagine vengono controllate ogni 30 minuti; i comandi ricevono risposta entro un minuto.</i>"
)


MENU_VERSION = 4
MENU = [
    {"command": "add", "description": "Aggiungi una pagina: /add link nome"},
    {"command": "list", "description": "Elenco delle pagine controllate"},
    {"command": "remove", "description": "Togli una pagina: /remove numero"},
    {"command": "check", "description": "Controlla subito tutte le pagine"},
    {"command": "help", "description": "Mostra la legenda dei comandi"},
    {"command": "start", "description": "Ricevi le notifiche in questa chat"},
    {"command": "stop", "description": "Smetti di ricevere le notifiche"},
]


def page_title(url):
    """Nome automatico: il titolo della pagina, altrimenti il nome del sito."""
    try:
        t = BeautifulSoup(download(url), "html.parser").title
        title = re.sub(r"\s+", " ", t.get_text()).strip() if t else ""
        # nome breve: "Bandi e Avvisi — Università di Ferrara" -> "Bandi e Avvisi"
        short = re.split(r"\s+[—–|·-]\s+", title)[0].strip()
        if len(short) >= 3:
            title = short
        if title:
            return title[:90]
    except Exception:
        pass
    return urlparse(url).netloc


# ---------------------------------------------------------------- comandi dal pannello web
# Il pannello lascia un segnale su ntfy.sh (servizio pubblico, nessun account).
# Il nome del canale è anche in index.html: chi lo conosce può mandare comandi,
# quindi: limite di azioni all'ora, tetto di pagine e avviso Telegram per ogni modifica.
NTFY_TOPIC = "webmonitoring-6486def06e09551e"
MAX_PANEL_ACTIONS_PER_HOUR = 20
MAX_SITES = 30


def handle_panel(state, sites):
    try:
        since = state.get("ntfy_since", "12h")
        r = requests.get(f"https://ntfy.sh/{NTFY_TOPIC}/json", params={"poll": "1", "since": since}, timeout=20)
        events = [json.loads(l) for l in r.text.splitlines() if l.strip()]
    except Exception as e:
        print(f"[pannello] ntfy non raggiungibile: {e}", file=sys.stderr)
        return False
    recent = [t for t in state.get("panel_actions", []) if minutes_since(t) < 60]
    changed = False
    for ev in events:
        if ev.get("event") != "message":
            continue
        state["ntfy_since"] = ev["id"]
        try:
            cmd = json.loads(ev.get("message", ""))
        except json.JSONDecodeError:
            continue
        action, url = cmd.get("action"), str(cmd.get("url", "")).strip()
        if len(recent) >= MAX_PANEL_ACTIONS_PER_HOUR:
            print("[pannello] troppe azioni nell'ultima ora, ignoro")
            continue
        recent.append(now())
        if action == "check":
            state["force_check"] = True
        elif action == "add" and re.match(r"^https?://\S+\.\S+$", url) and len(url) < 1000:
            if any(s["url"] == url for s in sites) or len(sites) >= MAX_SITES:
                continue
            site = {"url": url, "name": page_title(url), "id": site_id(url)}
            sites.append(site)
            changed = True  # l'avviso "👀 Inizio a tenere d'occhio…" arriva al primo controllo
        elif action == "remove":
            target = next((s for s in sites if s["url"] == url), None)
            if target:
                sites.remove(target)
                changed = True
                broadcast(state, f"🗑 Tolta dal pannello: <b>{escape(target['name'])}</b>")
    state["panel_actions"] = recent
    return changed


def handle_commands(state, sites):
    """Legge i messaggi arrivati al bot dall'ultimo controllo ed esegue i comandi."""
    res = tg("getUpdates", offset=state.get("offset", 0), timeout=0,
             allowed_updates=["message", "channel_post"])
    if not res or not res.get("ok"):
        return False
    sites_changed = False
    for upd in res.get("result", []):
        state["offset"] = upd["update_id"] + 1
        msg = upd.get("message") or upd.get("channel_post")
        if not msg or (msg.get("from") or {}).get("is_bot"):
            continue
        chat = msg["chat"]["id"]
        private = msg["chat"].get("type") == "private"
        text = msg.get("text", "").strip()
        text = BUTTONS.get(text, text)          # pulsanti fissi -> comandi
        if not text.startswith("/") and re.match(r"^https?://", text):
            text = "/add " + text   # basta incollare un link
        if not text.startswith("/"):
            continue
        cmd, _, arg = text.partition(" ")
        cmd = cmd.split("@")[0].lower()
        arg = arg.strip()

        if cmd == "/start":
            if chat not in state["chats"]:
                state["chats"].append(chat)
            link = dashboard_url()
            send(chat, "👋 Ciao! Da ora ricevi qui un avviso ogni volta che una delle pagine cambia.\n"
                       + (f"\n📋 Pannello: {link}\n" if link else "") + "\n" + HELP)
        elif cmd == "/stop":
            if chat in state["chats"]:
                state["chats"].remove(chat)
            send(chat, "🔕 Ok, niente più notifiche qui. Scrivi /start per riattivarle.")
        elif cmd == "/check":
            state["force_check"] = True
            send(chat, "🔄 Controllo tutte le pagine adesso.")
        elif cmd == "/panel":
            link = dashboard_url()
            send(chat, f"🌐 Pannello: {link}" if link else "Il pannello non è ancora disponibile.")
        elif cmd == "/help":
            send(chat, HELP)
        elif cmd == "/list":
            if not sites:
                send(chat, "Nessuna pagina monitorata. Aggiungine una con /add <i>link</i>")
            else:
                rows = [f"{i}. <a href=\"{escape(s['url'])}\">{escape(s['name'])}</a>"
                        for i, s in enumerate(sites, 1)]
                send(chat, "<b>Pagine monitorate</b>\n" + "\n".join(rows))
        elif cmd == "/add":
            url, _, name = arg.partition(" ")
            if not re.match(r"^https?://\S+\.\S+", url):
                send(chat, "Scrivi così: /add https://indirizzo-della-pagina Nome facoltativo")
                continue
            if any(s["url"] == url for s in sites):
                send(chat, "Questa pagina è già in elenco 👍")
                continue
            sites.append({"url": url, "name": name.strip() or page_title(url), "id": site_id(url)})
            sites_changed = True
            if chat not in state["chats"]:
                state["chats"].append(chat)
            send(chat, f"✅ Aggiunta: <b>{escape(sites[-1]['name'])}</b>\nLa controllo subito e poi ogni 30 minuti.")
        elif cmd == "/remove":
            target = None
            if arg.isdigit() and 1 <= int(arg) <= len(sites):
                target = sites[int(arg) - 1]
            else:
                target = next((s for s in sites if s["url"] == arg), None)
            if not target:
                send(chat, "Non trovo quella pagina. Usa /list per vedere i numeri, poi /remove <i>numero</i>")
                continue
            sites.remove(target)
            sites_changed = True
            send(chat, f"🗑 Non controllo più <b>{escape(target['name'])}</b>")
    return sites_changed


# ---------------------------------------------------------------- lettura pagine

EXPAND_JS = r"""
() => {
  // Apre le sezioni a scomparsa ("+", "apri/chiudi", accordion) senza seguire link verso altre pagine.
  const CONSENT = '[id*="cookie" i],[class*="cookie" i],[id*="consent" i],[class*="consent" i],[id*="Cybot"],[id*="onetrust" i],[class*="onetrust" i],[id*="iubenda" i],[class*="iubenda" i],[id*="didomi" i],[class*="gdpr" i],[id*="gdpr" i],[id*="usercentrics" i]';
  document.querySelectorAll('details:not([open])').forEach(d => { if (!d.closest(CONSENT)) d.open = true; });
  const sel = [
    '[aria-expanded="false"]', '.collapsed', '[data-toggle]', '[data-bs-toggle]',
    '[class*="accordion"]', '[class*="toggle"]', '[class*="collaps"]', '[class*="expand"]', '[class*="plus"]',
    'summary', 'button', '[role="button"]', 'a[href="#"]', 'a[href^="#"]', 'a[href^="javascript"]'
  ].join(',');
  let n = 0;
  for (const el of document.querySelectorAll(sel)) {
    if (el.dataset.wwClicked) continue;
    if (el.closest(CONSENT)) continue;
    const href = el.getAttribute('href');
    if (el.tagName === 'A' && href && !href.startsWith('#') && !href.startsWith('javascript')) continue;
    const txt = (el.innerText || '').trim();
    const looksLikeToggle = el.matches('[aria-expanded="false"], .collapsed, [data-toggle], [data-bs-toggle], summary')
      || /accordion|toggle|collaps|expand|plus/i.test(el.className || '') || txt === '+' || txt === '＋';
    if (!looksLikeToggle) continue;
    if (/cookie|accett|rifiut|login|accedi|cerca|search|menu|lingua|language/i.test(txt + ' ' + (el.className || ''))) continue;
    el.dataset.wwClicked = '1';
    try { el.click(); n++; } catch (e) {}
    if (n >= 300) break;
  }
  return n;
}
"""


def render_with_browser(url):
    """Per i siti che costruiscono la pagina con JavaScript, o che caricano il contenuto
    delle sezioni a scomparsa solo al clic: apre un vero browser, preme tutti i "+"
    (anche quelli dentro altre sezioni, fino a 5 livelli) e poi legge la pagina."""
    from playwright.sync_api import sync_playwright
    with sync_playwright() as p:
        browser = p.chromium.launch()
        page = browser.new_page(user_agent=UA, locale="it-IT")
        page.goto(url, wait_until="networkidle", timeout=60_000)
        clicks = 0
        for _ in range(5):                      # sezioni annidate: più giri
            n = page.evaluate(EXPAND_JS)
            clicks += n
            if page.url.split("#")[0] != url.split("#")[0]:   # un clic ha cambiato pagina: torno indietro
                page.goto(url, wait_until="networkidle", timeout=60_000)
            if not n:
                break
            try:
                page.wait_for_load_state("networkidle", timeout=8_000)
            except Exception:
                pass
            page.wait_for_timeout(800)
        html = page.content()
        browser.close()
        LAST_CLICKS[url] = clicks
        return html


LAST_CLICKS = {}   # quante sezioni sono state aperte, per verifica


def download(url):
    r = requests.get(url, timeout=45, headers={
        "User-Agent": UA, "Accept-Language": "it-IT,it;q=0.9,en;q=0.8",
        "Accept": "text/html,application/xhtml+xml,*/*;q=0.8"})
    r.raise_for_status()
    if not r.encoding or r.encoding.lower() == "iso-8859-1":
        r.encoding = r.apparent_encoding
    return r.text


def extract_lines(html, site):
    """Trasforma la pagina in righe di testo. Le sezioni a scomparsa ("apri/chiudi") sono
    comprese: il loro testo è già nella pagina, solo nascosto alla vista."""
    soup = BeautifulSoup(html, "html.parser")
    for t in soup(["script", "style", "noscript", "svg", "iframe", "template", "head"]):
        t.decompose()
    # banner dei cookie / consenso: cambiano spesso e non interessano
    consent = re.compile(r"cookie|consent|cybot|onetrust|iubenda|didomi|gdpr|usercentrics", re.I)
    for t in soup.find_all(lambda tag: tag.name not in ("html", "body") and (
            consent.search(tag.get("id") or "") or consent.search(" ".join(tag.get("class") or [])))):
        if not t.decomposed:
            t.decompose()
    for br in soup.find_all("br"):
        br.replace_with(NavigableString("\n"))
    for t in soup.find_all(BLOCK_TAGS):
        t.insert_before(NavigableString("\n"))
        t.insert_after(NavigableString("\n"))

    if site.get("selector"):
        parts = soup.select(site["selector"])
        if not parts:
            raise ValueError(f"la parte indicata ({site['selector']}) non c'è più nella pagina")
    else:
        parts = [soup.body or soup]

    lines = []
    for part in parts:
        for line in part.get_text().splitlines():
            line = re.sub(r"\s+", " ", line).strip()
            if line:
                lines.append(line)
        # allegati (bandi, graduatorie…): un PDF nuovo conta come cambiamento
        for a in part.find_all("a", href=True):
            href = urljoin(site["url"], a["href"])
            path = urlparse(href).path
            if path.lower().endswith(DOC_EXT):
                lines.append(f"📎 {unquote(path.rsplit('/', 1)[-1])}")

    ignore = [re.compile(x, re.I) for x in (site.get("ignore") or [])]
    lines = [l for l in lines if not any(rx.search(l) for rx in ignore)]
    if not lines:
        raise ValueError("la pagina è vuota")
    return lines


def fetch_lines(site):
    html = None
    if site.get("js"):
        try:
            html = render_with_browser(site["url"])
        except Exception as e:  # browser non disponibile: lettura semplice
            print(f"[browser] {site['name']}: {e} — uso la lettura semplice")
    if html is None:
        html = download(site["url"])
    return extract_lines(html, site)


# ---------------------------------------------------------------- confronto

def compare(old, new):
    added, removed = [], []
    for op, i1, i2, j1, j2 in difflib.SequenceMatcher(None, old, new, autojunk=False).get_opcodes():
        if op in ("replace", "delete"):
            removed += old[i1:i2]
        if op in ("replace", "insert"):
            added += new[j1:j2]
    return added, removed


def bullet_list(lines):
    out = [f"• {escape(l[:220] + ('…' if len(l) > 220 else ''))}" for l in lines[:MAX_LINES_IN_MSG]]
    if len(lines) > MAX_LINES_IN_MSG:
        out.append(f"<i>…e altre {len(lines) - MAX_LINES_IN_MSG} righe</i>")
    return "\n".join(out)


def change_message(site, added, removed):
    link = dashboard_url()
    head = (f"🔔 <b>{escape(site['name'])}</b> è cambiata\n"
            f"<a href=\"{escape(site['url'])}\">Apri la pagina</a>"
            + (f" · <a href=\"{link}#{site['id']}\">Dettagli</a>" if link else ""))
    body = []
    if added:
        body.append("➕ <b>Aggiunto</b>\n" + bullet_list(added))
    if removed:
        body.append("➖ <b>Tolto</b>\n" + bullet_list(removed))
    if not body:
        body.append("Cambiato l'ordine dei contenuti.")
    return head + "\n\n" + "\n\n".join(body)


def check(site, state, entry):
    sid = site["id"]
    snap = SNAP_DIR / f"{sid}.txt"
    entry["last_check"] = now()
    try:
        lines = fetch_lines(site)
    except Exception as e:
        err = re.sub(r"\s+", " ", str(e))[:300] or e.__class__.__name__
        n = state["errors"].get(sid, 0) + 1
        state["errors"][sid] = n
        entry.update(ok=False, error=err)
        print(f"[errore] {site['name']}: {err}")
        if n == ERRORS_BEFORE_ALERT:
            broadcast(state, f"⚠️ Non riesco a leggere <b>{escape(site['name'])}</b> da {n} controlli.\n"
                             f"<i>{escape(err)}</i>")
        return
    if state["errors"].pop(sid, 0) >= ERRORS_BEFORE_ALERT:
        broadcast(state, f"✅ <b>{escape(site['name'])}</b> è di nuovo raggiungibile.")
    entry.update(ok=True, error=None, lines=len(lines))
    if site["url"] in LAST_CLICKS:
        entry["expanded"] = LAST_CLICKS[site["url"]]
    entry.setdefault("first_seen", now())

    SNAP_DIR.mkdir(parents=True, exist_ok=True)
    if not snap.exists():
        snap.write_text("\n".join(lines), encoding="utf-8")
        if entry.get("first_seen"):
            print(f"[rifatta] {site['name']}: {len(lines)} righe salvate")
            return
        entry["first_seen"] = now()
        print(f"[nuovo] {site['name']}: {len(lines)} righe salvate")
        broadcast(state, f"👀 Inizio a tenere d'occhio <b>{escape(site['name'])}</b>. "
                         "Ti scrivo appena cambia qualcosa.")
        return

    old = snap.read_text(encoding="utf-8").splitlines()
    if old == lines:
        print(f"[uguale] {site['name']}")
        return
    added, removed = compare(old, lines)
    snap.write_text("\n".join(lines), encoding="utf-8")
    hist_file = HIST_DIR / f"{sid}.json"
    hist = load_json(hist_file, [])
    hist.insert(0, {"time": now(), "added": added[:200], "removed": removed[:200]})
    save_json(hist_file, hist[:MAX_HISTORY])
    entry["last_change"] = now()
    first = ("+ " + added[0]) if added else ("− " + removed[0]) if removed else "Cambiato l'ordine dei contenuti"
    entry["preview"] = first[:160]
    entry["more"] = max(len(added) + len(removed) - 1, 0)
    entry["changes"] = entry.get("changes", 0) + 1
    print(f"[CAMBIATO] {site['name']}: +{len(added)} -{len(removed)}")
    broadcast(state, change_message(site, added, removed))


# ---------------------------------------------------------------- main

CHECK_EVERY_MIN = int(os.environ.get("CHECK_EVERY_MIN", "30"))


def minutes_since(iso):
    if not iso:
        return 10**6
    return (datetime.now(timezone.utc) - datetime.fromisoformat(iso)).total_seconds() / 60


def main():
    """Ogni chiamata legge i comandi del bot. Le pagine vengono controllate solo ogni
    CHECK_EVERY_MIN minuti (o subito, con /check o se una pagina è appena stata aggiunta)."""
    state = load_json(STATE_FILE, {})
    state.setdefault("chats", [])
    state.setdefault("errors", {})
    status = load_json(STATUS_FILE, {})
    status_before = json.dumps(status, sort_keys=True)  # per capire se qualcosa è cambiato
    old_entries = {e["id"]: e for e in status.get("sites", [])}

    sites = load_sites()
    changed = handle_commands(state, sites)
    changed = handle_panel(state, sites) or changed
    if changed:
        save_sites(sites)

    full = state.pop("force_check", False) or minutes_since(status.get("updated")) >= CHECK_EVERY_MIN - 1
    entries = []
    for site in sites:
        entry = old_entries.get(site["id"], {"id": site["id"], "changes": 0})
        entry.update(name=site["name"], url=site["url"])
        if full or site["id"] not in old_entries:
            check(site, state, entry)
        entries.append(entry)

    # pulizia delle pagine tolte dall'elenco
    alive = {s["id"] for s in sites}
    for folder in (SNAP_DIR, HIST_DIR):
        for f in folder.glob("*") if folder.exists() else []:
            if f.stem not in alive:
                f.unlink()
    state["errors"] = {k: v for k, v in state["errors"].items() if k in alive}

    # una volta sola: toglie i pulsanti fissi mostrati in precedenza
    if TOKEN and state.get("keyboard_version") not in (None, KEYBOARD_VERSION):
        for chat in state["chats"]:
            tg("sendMessage", chat_id=chat, text="Ok, tornato come prima 👍",
               reply_markup={"remove_keyboard": True})
    state["keyboard_version"] = KEYBOARD_VERSION

    # menu comandi di Telegram (pulsante "Menu" e lista che appare scrivendo "/")
    if TOKEN and state.get("menu_version") != MENU_VERSION:
        res = tg("setMyCommands", commands=MENU)
        if res and res.get("ok"):
            state["menu_version"] = MENU_VERSION

    if TOKEN and not state.get("bot"):
        me = tg("getMe")
        if me and me.get("ok"):
            state["bot"] = me["result"]["username"]

    state.pop("last_updates", None)  # pulizia della diagnosi temporanea
    if SENT:
        state["last_sends"] = (SENT + state.get("last_sends", []))[:10]
    if TG_ERRORS:
        state["tg_errors"] = (TG_ERRORS + state.get("tg_errors", []))[:10]
    save_json(STATE_FILE, state)
    new_status = {"updated": now() if full else status.get("updated"), "bot": state.get("bot", ""),
                  "repo": REPO, "subscribers": len(state["chats"]), "sites": entries}
    if json.dumps(new_status, sort_keys=True) != status_before:
        save_json(STATUS_FILE, new_status)


if __name__ == "__main__":
    main()
