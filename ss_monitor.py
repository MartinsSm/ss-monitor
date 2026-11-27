#!/usr/bin/env python3
"""
ss.lv dzīvokļu sludinājumu monitors ar cenu sekošanu.

1) Periodiski nolasa ss.lv sarakstus, filtrē pēc config.json kritērijiem
   un sūta paziņojumu par katru JAUNU atbilstošo sludinājumu.
2) Seko cenām:
   - automātiski visiem atrastajiem atbilstošajiem sludinājumiem (track_days dienas);
   - sludinājumiem, kas atzīmēti ar "Monitorēt" (GitHub Issue ar virsrakstu
     "[monitorēt] ..." un ss.lv saiti). Aizverot Issue, monitorings beidzas.
   Cenai samazinoties, tiek sūtīts paziņojums.
3) Uztur TRACKED.md tabulu ar visiem sekotajiem sludinājumiem un cenu vēsturi.

Nepieciešams tikai Python 3.8+.

Lietošana:
    python ss_monitor.py                 # darbojas nepārtraukti
    python ss_monitor.py --once          # viena pārbaude (GitHub Actions / cron)
    python ss_monitor.py --test-notify   # testa paziņojums
"""
import argparse
import json
import os
import re
import sys
import time
import urllib.error
import urllib.parse
import urllib.request
from datetime import datetime, timezone
from html.parser import HTMLParser
from pathlib import Path

BASE = "https://www.ss.lv"
UA = ("Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
      "(KHTML, like Gecko) Chrome/124.0 Safari/537.36")
HERE = Path(__file__).resolve().parent
WATCH_PREFIX = "[monitorēt]"
IGNORE_PREFIX = "[ignorēt]"


def now_ts():
    return int(time.time())


def today():
    return datetime.now(timezone.utc).strftime("%Y-%m-%d")


def eur(v):
    if v is None:
        return "?"
    return f"{int(round(v)):,}".replace(",", " ") + " €"


def norm_url(url):
    """Vienots atslēgas formāts: /msg/lv/.../xxxx.html"""
    m = re.search(r"/msg/[a-z]{2}/([^?#\s\"'<>]+?\.html)", url or "")
    if not m:
        return None
    return "/msg/lv/" + m.group(1)


def full_url(key):
    return BASE + key


# ---------------------------------------------------------------- saraksta parsēšana

class ListingParser(HTMLParser):
    """Izvelk sludinājumu rindas (<tr id="tr_123...">) un kolonnu galveni."""

    def __init__(self):
        super().__init__(convert_charrefs=True)
        self.header = None
        self.rows = []
        self._row = None
        self._is_head = False
        self._cell = None

    def handle_starttag(self, tag, attrs):
        a = dict(attrs)
        if tag == "tr":
            rid = a.get("id") or ""
            if rid == "head_line":
                self._is_head = True
                self._row = {"cells": []}
            elif re.fullmatch(r"tr_\d+", rid):
                self._is_head = False
                self._row = {"id": rid[3:], "href": None, "cells": []}
            else:
                self._row = None
        elif self._row is not None:
            if tag == "td":
                try:
                    span = int(a.get("colspan") or 1)
                except ValueError:
                    span = 1
                self._cell = {"text": [], "span": span}
            elif tag == "a" and not self._is_head:
                href = a.get("href") or ""
                if "/msg/" in href and not self._row["href"]:
                    self._row["href"] = urllib.parse.urljoin(BASE, href)
            elif tag == "br" and self._cell is not None:
                self._cell["text"].append("\x00")

    def handle_data(self, data):
        if self._cell is not None:
            self._cell["text"].append(data)

    def handle_endtag(self, tag):
        if self._row is None:
            return
        if tag == "td" and self._cell is not None:
            parts = [re.sub(r"\s+", " ", x).strip()
                     for x in "".join(self._cell["text"]).split("\x00")]
            parts = [x for x in parts if x]
            self._row["cells"].append((" ".join(parts), self._cell["span"], parts))
            self._cell = None
        elif tag == "tr":
            if self._is_head:
                hdr = []
                for text, span, _ in self._row["cells"]:
                    hdr.extend([text] * span)
                self.header = hdr
            elif self._row.get("href"):
                self.rows.append(self._row)
            self._row = None
            self._is_head = False


def _key_for(col):
    c = col.lower()
    if "cena" in c and "m2" in c:
        return "price_m2"
    if "cena" in c:
        return "price"
    if c.startswith("m2") or c == "m²":
        return "area"
    if c.startswith("ist"):
        return "rooms"
    if c.startswith("stāv"):
        return "floor"
    if c.startswith("sērija"):
        return "series"
    if c.startswith("iela"):
        return "street"
    if c.startswith("pils") or c.startswith("rajon") or c.startswith("pag"):
        return "district"
    return c


def _num(s):
    """'1,200 €/mēn.' -> 1200 ; '30 000 €' -> 30000 ; '54.5' -> 54.5 ; 'Citi' -> None"""
    if not s:
        return None
    m = re.search(r"\d[\d\s,]*(?:\.\d+)?", s)
    if not m:
        return None
    raw = re.sub(r"[\s,]", "", m.group(0))
    try:
        return float(raw)
    except ValueError:
        return None


def _floor(ad):
    fl = re.match(r"\s*(\d+)\s*/\s*(\d+)", ad.get("floor") or "")
    ad["floor_num"] = int(fl.group(1)) if fl else None
    ad["floors_total"] = int(fl.group(2)) if fl else None


def parse_listings(html_text):
    p = ListingParser()
    p.feed(html_text)
    header = p.header or []
    out = []
    for r in p.rows:
        cells = [c[0] for c in r["cells"]]
        ad = {"id": r["id"], "url": r["href"], "key": norm_url(r["href"]),
              "description": cells[2] if len(cells) > 2 else ""}
        for i, text in enumerate(cells):
            if i < 3 or i >= len(header):
                continue
            key = _key_for(header[i])
            parts = r["cells"][i][2]
            if key == "district" and len(parts) >= 2:
                ad["district"], ad["street"] = parts[0], " ".join(parts[1:])
            else:
                ad[key] = text
        ad["price_num"] = _num(ad.get("price"))
        ad["rooms_num"] = _num(ad.get("rooms"))
        ad["area_num"] = _num(ad.get("area"))
        _floor(ad)
        if ad["key"]:
            out.append(ad)
    return out


# ---------------------------------------------------------------- sludinājuma lapa

def _strip(html_fragment):
    t = re.sub(r"<[^>]+>", " ", html_fragment)
    t = (t.replace("&nbsp;", " ").replace("&euro;", "€").replace("&amp;", "&"))
    t = re.sub(r"\[\s*Karte\s*\]", "", t)
    return re.sub(r"\s+", " ", t).strip()


def parse_ad_page(html_text):
    """Atgriež dict ar price u.c. laukiem, vai None, ja sludinājums nav atrasts."""
    def field(*patterns):
        for p in patterns:
            m = re.search(p, html_text, re.S | re.I)
            if m:
                return _strip(m.group(1))
        return None

    price_txt = field(r'class="ads_price"[^>]*>(.*?)</td>',
                      r'id="tdo_8"[^>]*>(.*?)</td>')
    if not price_txt:
        return None
    info = {
        "price": _num(price_txt.split("(")[0]),
        "price_text": price_txt,
        "district": field(r'id="tdo_856"[^>]*>(.*?)</td>'),
        "street": field(r'id="tdo_11"[^>]*>(.*?)</td>'),
        "rooms": field(r'id="tdo_1"[^>]*>(.*?)</td>'),
        "area": field(r'id="tdo_3"[^>]*>(.*?)</td>'),
        "floor": field(r'id="tdo_4"[^>]*>(.*?)</td>'),
        "series": field(r'id="tdo_6"[^>]*>(.*?)</td>'),
        "date": field(r'Datums:\s*(\d{2}\.\d{2}\.\d{4})'),
    }
    return info


# ---------------------------------------------------------------- filtri

def _between(val, lo, hi):
    if lo is None and hi is None:
        return True
    if val is None:
        return False
    if lo is not None and val < lo:
        return False
    if hi is not None and val > hi:
        return False
    return True


def district_excluded(ad, f):
    ex = [d.lower() for d in f.get("districts_exclude") or []]
    if not ex:
        return False
    text = " ".join([ad.get("district") or "", ad.get("street") or ""]).lower()
    return any(d in text for d in ex)


def matches(ad, f):
    if not _between(ad.get("price_num"), f.get("price_min"), f.get("price_max")):
        return False
    if not _between(ad.get("rooms_num"), f.get("rooms_min"), f.get("rooms_max")):
        return False
    if not _between(ad.get("area_num"), f.get("area_min"), f.get("area_max")):
        return False
    if not _between(ad.get("floor_num"), f.get("floor_min"), f.get("floor_max")):
        return False
    if (f.get("floors_total_min") and ad.get("floors_total") is not None
            and ad["floors_total"] < f["floors_total_min"]):
        return False
    if f.get("not_first_floor") and ad.get("floor_num") == 1:
        return False
    if (f.get("not_last_floor") and ad.get("floor_num") is not None
            and ad.get("floor_num") == ad.get("floors_total")):
        return False
    series = [s.lower() for s in f.get("series") or []]
    if series and (ad.get("series") or "").lower() not in series:
        return False
    if district_excluded(ad, f):
        return False
    text = " ".join([ad.get("description", ""), ad.get("street") or "",
                     ad.get("district") or ""]).lower()
    any_kw = [k.lower() for k in f.get("keywords_any") or []]
    if any_kw and not any(k in text for k in any_kw):
        return False
    for k in f.get("keywords_exclude") or []:
        if k.lower() in text:
            return False
    streets = [s.lower() for s in f.get("streets") or []]
    if streets and not any(s in (ad.get("street") or "").lower() for s in streets):
        return False
    return True


# ---------------------------------------------------------------- tīkls

def fetch(url, timeout=30):
    req = urllib.request.Request(url, headers={"User-Agent": UA,
                                               "Accept-Language": "lv,en;q=0.8"})
    with urllib.request.urlopen(req, timeout=timeout) as resp:
        charset = resp.headers.get_content_charset() or "utf-8"
        return resp.geturl(), resp.read().decode(charset, errors="replace")


def page_url(base_url, n):
    base_url = base_url.rstrip("/") + "/"
    return base_url if n == 1 else f"{base_url}page{n}.html"


def collect(search, pages=None):
    ads, seen_ids = [], set()
    for n in range(1, int(pages or search.get("max_pages", 2)) + 1):
        final_url, text = fetch(page_url(search["url"], n))
        if n > 1 and final_url.rstrip("/") == search["url"].rstrip("/"):
            break
        page_ads = [a for a in parse_listings(text) if a["id"] not in seen_ids]
        if not page_ads:
            break
        for a in page_ads:
            seen_ids.add(a["id"])
        ads.extend(page_ads)
        time.sleep(1.5)
    return ads


def post_json(url, payload, headers=None, method="POST"):
    data = json.dumps(payload).encode("utf-8") if payload is not None else None
    h = {"Content-Type": "application/json", "User-Agent": "ss-monitor"}
    h.update(headers or {})
    req = urllib.request.Request(url, data=data, headers=h, method=method)
    with urllib.request.urlopen(req, timeout=20) as r:
        body = r.read()
        return json.loads(body) if body else None


# ---------------------------------------------------------------- GitHub Issues ("Monitorēt")

def gh_repo(cfg):
    return os.environ.get("GITHUB_REPOSITORY") or cfg.get("github_repo") or ""


def gh_api(method, path, payload=None):
    token = os.environ.get("GITHUB_TOKEN")
    if not token:
        return None
    return post_json("https://api.github.com" + path, payload, method=method,
                     headers={"Authorization": f"Bearer {token}",
                              "Accept": "application/vnd.github+json"})


def watch_link(cfg, key, label):
    repo = gh_repo(cfg)
    if not repo:
        return None
    q = urllib.parse.urlencode({"title": f"{WATCH_PREFIX} {label}"[:200],
                                "body": full_url(key)})
    return f"https://github.com/{repo}/issues/new?{q}"


def issue_button(cfg, kind, key, label):
    """ntfy poga, kas ar vienu pieskārienu izveido Issue (vajag WATCH_TOKEN)."""
    repo = gh_repo(cfg)
    token = os.environ.get("WATCH_TOKEN")
    prefix = WATCH_PREFIX if kind == "watch" else IGNORE_PREFIX
    text = "Monitorēt" if kind == "watch" else "Nav interesanti"
    if kind == "stop":
        text = "Beigt monitorēt"
    if not repo:
        return None
    if not token:
        if kind != "watch":
            return None
        return {"action": "view", "label": text, "url": watch_link(cfg, key, label)}
    body = json.dumps({"title": f"{prefix} {label}"[:200], "body": full_url(key)},
                      ensure_ascii=False)
    return {"action": "http", "label": text, "method": "POST", "clear": True,
            "url": f"https://api.github.com/repos/{repo}/issues",
            "headers": {"Authorization": f"Bearer {token}",
                        "Accept": "application/vnd.github+json"},
            "body": body}


def close_issue(cfg, number, comment=None):
    repo = gh_repo(cfg)
    if not number or not repo:
        return
    if comment:
        issue_comment(cfg, number, comment)
    try:
        gh_api("PATCH", f"/repos/{repo}/issues/{number}", {"state": "closed"})
    except Exception as e:
        print(f"! Neizdevās aizvērt #{number}: {e}", file=sys.stderr)


def open_watch_issues(cfg):
    """Atgriež (watch, ignore) — {key: issue_nr} — vai None."""
    repo = gh_repo(cfg)
    if not repo or not os.environ.get("GITHUB_TOKEN"):
        return None
    out, ign = {}, {}
    try:
        page = 1
        while True:
            items = gh_api("GET", f"/repos/{repo}/issues?state=open&per_page=100&page={page}")
            if not items:
                break
            for it in items:
                if "pull_request" in it:
                    continue
                title = (it.get("title") or "").lower()
                if title.startswith("[monitor") or title.startswith("monitor"):
                    target = out
                elif title.startswith("[ignor") or title.startswith("ignor"):
                    target = ign
                else:
                    continue
                key = norm_url((it.get("body") or "") + " " + (it.get("title") or ""))
                if key:
                    target.setdefault(key, []).append(it["number"])
            if len(items) < 100:
                break
            page += 1
    except Exception as e:
        print(f"! GitHub Issues kļūda: {e}", file=sys.stderr)
        return None
    return out, ign


def issue_comment(cfg, number, text):
    repo = gh_repo(cfg)
    if not number or not repo:
        return
    try:
        gh_api("POST", f"/repos/{repo}/issues/{number}/comments", {"body": text})
    except Exception as e:
        print(f"! Neizdevās komentēt #{number}: {e}", file=sys.stderr)


# ---------------------------------------------------------------- paziņojumi

def notify(cfg, title, body, click=None, actions=None, priority=3):
    n = cfg.get("notify", {})
    print(f"\n=== {title}\n{body}\n", flush=True)
    ntfy = n.get("ntfy") or {}
    if ntfy.get("topic"):
        try:
            server = (ntfy.get("server") or "https://ntfy.sh").rstrip("/")
            payload = {"topic": ntfy["topic"], "title": title, "message": body,
                       "priority": priority}
            if click:
                payload["click"] = click
            if actions:
                payload["actions"] = actions[:3]
            headers = {}
            if ntfy.get("token"):
                headers["Authorization"] = f"Bearer {ntfy['token']}"
            post_json(server + "/", payload, headers)
        except Exception as e:
            print(f"  ! ntfy kļūda: {e}", file=sys.stderr)
    tg = n.get("telegram") or {}
    if tg.get("bot_token") and tg.get("chat_id"):
        try:
            text = f"{title}\n\n{body}"
            for a in actions or []:
                text += f"\n{a['label']}: {a['url']}"
            post_json(f"https://api.telegram.org/bot{tg['bot_token']}/sendMessage",
                      {"chat_id": tg["chat_id"], "text": text})
        except Exception as e:
            print(f"  ! Telegram kļūda: {e}", file=sys.stderr)


def badges(cfg, series, price):
    b = ""
    pref = [s.lower() for s in cfg.get("preferred_series") or []]
    if series and any(p in series.lower() for p in pref):
        b += "⭐"
    tp = cfg.get("target_price")
    if tp and price is not None and price <= tp:
        b += "🎯"
    return (b + " ") if b else ""


def ad_label(ad):
    parts = []
    if ad.get("rooms"):
        parts.append(f"{ad['rooms']} ist.")
    if ad.get("area"):
        parts.append(re.sub(r"\s*m²", "", str(ad["area"])) + " m²")
    if ad.get("floor"):
        parts.append(f"stāvs {ad['floor']}")
    if ad.get("series"):
        parts.append(ad["series"])
    loc = " ".join(x for x in [ad.get("district"), ad.get("street")] if x)
    if loc:
        parts.append(loc)
    return ", ".join(parts)


# ---------------------------------------------------------------- stāvoklis

def load_state(path):
    try:
        st = json.loads(path.read_text(encoding="utf-8"))
    except (FileNotFoundError, json.JSONDecodeError):
        st = {}
    st.setdefault("seen", {})
    st.setdefault("tracked", {})
    return st


def save_state(path, state):
    for k in state["seen"]:
        state["seen"][k] = state["seen"][k][-3000:]
    tmp = path.with_suffix(".tmp")
    tmp.write_text(json.dumps(state, ensure_ascii=False, indent=1), encoding="utf-8")
    tmp.replace(path)


def track(state, key, info, source, price):
    t = state["tracked"].get(key)
    if t is None:
        t = {"label": "", "series": None, "first_price": price, "price": price,
             "history": [[today(), price]] if price is not None else [],
             "added": now_ts(), "last_check": now_ts() if price is not None else 0,
             "sources": [], "issue": None, "status": "active", "miss": 0}
        state["tracked"][key] = t
    if source not in t["sources"]:
        t["sources"].append(source)
    if info:
        lbl = ad_label(info)
        if lbl:
            t["label"] = lbl
        if info.get("series"):
            t["series"] = info["series"]
    if t["status"] != "active":
        t["status"] = "active"
    return t


def ad_buttons(cfg, key, label, watched=False):
    acts = [{"action": "view", "label": "Atvērt", "url": full_url(key)}]
    if watched:
        b = issue_button(cfg, "stop", key, label)
        if b:
            acts.append(b)
    else:
        for kind in ("watch", "ignore"):
            b = issue_button(cfg, kind, key, label)
            if b:
                acts.append(b)
    return acts


def apply_price(cfg, key, t, price):
    """Atjauno cenu; paziņo par samazinājumu. Atgriež True, ja cena mainījās."""
    t["last_check"] = now_ts()
    t["miss"] = 0
    if price is None:
        return False
    old = t.get("price")
    if t.get("first_price") is None:
        t["first_price"] = price
    if old is None:
        t["price"] = price
        t["history"].append([today(), price])
        if t.get("issue"):
            issue_comment(cfg, t["issue"], f"👀 Sāku monitorēt. Pašreizējā cena: **{eur(price)}**")
        return True
    if abs(price - old) < 1:
        return False
    t["price"] = price
    t["history"].append([today(), price])
    diff = price - old
    pct = diff / old * 100 if old else 0
    first = t.get("first_price") or old
    if diff < 0:
        b = badges(cfg, t.get("series"), price)
        title = f"📉 {b}Cena samazināta: {eur(old)} → {eur(price)} ({pct:.1f}%)"
        body = (f"{t.get('label') or ''}\n"
                f"Sākotnējā cena: {eur(first)}, kopā {eur(price - first)}\n"
                f"{full_url(key)}")
        notify(cfg, title, body, click=full_url(key), priority=4,
               actions=ad_buttons(cfg, key, t.get("label") or "", watched=bool(t.get("issue"))))
        issue_comment(cfg, t.get("issue"), f"📉 Cena samazināta: {eur(old)} → **{eur(price)}** ({pct:.1f}%)")
    else:
        print(f"[cena] {key}: {eur(old)} → {eur(price)} (+{pct:.1f}%)")
        issue_comment(cfg, t.get("issue"), f"📈 Cena palielināta: {eur(old)} → **{eur(price)}** (+{pct:.1f}%)")
    return True


def fetch_ad(key):
    """Atgriež (status, info): status = 'ok' | 'gone' | 'error'."""
    try:
        final_url, text = fetch(full_url(key))
    except urllib.error.HTTPError as e:
        return ("gone", None) if e.code in (404, 410) else ("error", None)
    except (urllib.error.URLError, TimeoutError, OSError):
        return "error", None
    if "/msg/" not in final_url:
        return "gone", None
    info = parse_ad_page(text)
    return ("ok", info) if info else ("gone", None)


# ---------------------------------------------------------------- galvenais cikls

def age_days(d):
    try:
        dt = datetime.strptime(d, "%d.%m.%Y").replace(tzinfo=timezone.utc)
    except (TypeError, ValueError):
        return None
    return (datetime.now(timezone.utc) - dt).days


def send_new_ad(cfg, a):
    b = badges(cfg, a.get("series"), a.get("price_num"))
    title = f"🏠 {b}{a.get('price') or ''} · {a.get('street') or ''}".strip()
    body = ad_label(a)
    if a.get("date"):
        body += f"\nIevietots: {a['date']}"
    desc = a.get("description", "")
    if desc:
        body += "\n\n" + (desc[:250] + "…" if len(desc) > 250 else desc)
    actions = ad_buttons(cfg, a["key"], f"{a.get('price') or ''} {ad_label(a)}")
    notify(cfg, title, body, click=a["url"], actions=actions,
           priority=4 if b else 3)


def run_searches(cfg, state, notify_existing):
    tr = cfg.get("tracking", {})
    auto_track = tr.get("track_matched", True)
    first_matches = []
    for s in cfg["searches"]:
        name = s.get("name") or s["url"]
        f = s.get("filters", {})
        first_run = name not in state["seen"]
        known = set(state["seen"].get(name, []))
        try:
            ads = collect(s, s.get("first_run_pages", 50) if first_run else None)
        except (urllib.error.URLError, TimeoutError, OSError) as e:
            print(f"! Neizdevās ielādēt '{name}': {e}", file=sys.stderr)
            continue

        # bezmaksas cenu atjauninājums sekotajiem, kas redzami sarakstā
        for a in ads:
            t = state["tracked"].get(a["key"])
            if t and t["status"] == "active" and a.get("price_num") is not None:
                apply_price(cfg, a["key"], t, a["price_num"])

        new = [a for a in ads if a["id"] not in known]
        hits = [a for a in new if matches(a, f)]
        sent = 0
        for a in reversed(hits):
            # precizējam no sludinājuma lapas (rajons u.c.)
            status, info = fetch_ad(a["key"])
            time.sleep(1)
            if status == "ok":
                for k in ("district", "street", "series", "rooms", "area", "floor"):
                    if info.get(k) and not a.get(k):
                        a[k] = info[k]
                if info.get("district"):
                    a["district"] = info["district"]
                a["date"] = info.get("date")
                if district_excluded(a, f):
                    continue
            if auto_track:
                track(state, a["key"], a, "auto", a.get("price_num"))
            if first_run and not notify_existing:
                first_matches.append(a)
                continue
            send_new_ad(cfg, a)
            sent += 1
        state["seen"].setdefault(name, []).extend(a["id"] for a in new)
        print(f"[{time.strftime('%H:%M:%S')}] {name}: {len(ads)} sludinājumi, "
              f"{len(new)} jauni, {len(hits)} atbilst, {sent} paziņoti.", flush=True)
    if first_matches:
        repo = gh_repo(cfg)
        link = f"https://github.com/{repo}/blob/main/TRACKED.md" if repo else None
        days = int(cfg.get("first_run_notify_days", 5))
        if len(first_matches) <= int(cfg.get("first_run_notify_max", 10)):
            pick = first_matches
        else:
            pick = [a for a in first_matches
                    if age_days(a.get("date")) is not None and age_days(a.get("date")) <= days]
        extra = f"Par {len(pick)} no tiem sūtu atsevišķus paziņojumus ar pogām. " if pick else ""
        notify(cfg, f"✅ Monitors palaists: atrasti {len(first_matches)} atbilstoši sludinājumi",
               extra + "Visi ir sarakstā TRACKED.md. Turpmāk saņemsi paziņojumu par katru jaunu.",
               click=link)
        for a in pick:
            send_new_ad(cfg, a)


def sync_issues(cfg, state):
    res = open_watch_issues(cfg)
    if res is None:
        return
    issues, ignores = res
    # ja nospiestas abas pogas, noteicošā ir pēdējā
    for key in list(ignores):
        if key in issues and max(issues[key]) > max(ignores[key]):
            for n in ignores.pop(key):
                close_issue(cfg, n)
    # "Nav interesanti" / "Beigt monitorēt": pārtrauc visu sekošanu un aizver Issues
    for key, nums in ignores.items():
        t = state["tracked"].get(key)
        if t is None:
            t = track(state, key, None, "issue", None)
        for wn in issues.pop(key, []):
            close_issue(cfg, wn, "🛑 Monitorēšana pārtraukta.")
        t["status"] = "ignored"
        t["sources"] = []
        t["issue"] = None
        t.pop("confirm", None)
        for n in nums:
            close_issue(cfg, n)
        print(f"[ignorēts] {key}")
    for key, nums in issues.items():
        num = max(nums)
        for extra in nums:
            if extra != num:
                close_issue(cfg, extra, f"Dublikāts, skat. #{num}.")
        t = state["tracked"].get(key)
        if t is None:
            t = track(state, key, None, "issue", None)
            t["last_check"] = 0
        elif "issue" not in t["sources"] or t["status"] != "active":
            if "issue" not in t["sources"]:
                t["sources"].append("issue")
            t["last_check"] = 0
        if t.get("issue") != num:
            t["confirm"] = True
        t["issue"] = num
        t["status"] = "active"
    for key, t in state["tracked"].items():
        if t.get("issue") and key not in issues:
            t["issue"] = None
            if "issue" in t["sources"]:
                t["sources"].remove("issue")
            if not t["sources"]:
                t["status"] = "stopped"


def check_prices(cfg, state, only_new=False):
    tr = cfg.get("tracking", {})
    every = float(tr.get("price_check_hours", 6)) * 3600
    track_days = float(tr.get("track_days", 60)) * 86400
    limit = int(tr.get("max_price_checks_per_run", 15))
    now = now_ts()
    cands = []
    for key, t in state["tracked"].items():
        if t["status"] != "active":
            continue
        if t["sources"] == ["auto"] and now - t["added"] > track_days:
            t["status"] = "expired"
            continue
        if only_new and t.get("last_check"):
            continue
        if now - (t.get("last_check") or 0) >= every:
            cands.append((t.get("last_check") or 0, key))
    cands.sort()
    for _, key in cands[:limit]:
        t = state["tracked"][key]
        status, info = fetch_ad(key)
        time.sleep(1.5)
        if status == "ok":
            if info:
                if info.get("series"):
                    t["series"] = info["series"]
                lbl = ad_label(info)
                if lbl:
                    t["label"] = lbl
            apply_price(cfg, key, t, info.get("price") if info else None)
            if t.pop("confirm", None):
                notify(cfg, f"👀 Monitorēšana ieslēgta: {eur(t.get('price'))}",
                       f"{t.get('label') or ''}\nPaziņošu, ja cena samazināsies.",
                       click=full_url(key),
                       actions=ad_buttons(cfg, key, t.get("label") or "", watched=True))
        elif status == "gone":
            t["miss"] = t.get("miss", 0) + 1
            t["last_check"] = now_ts()
            if t["miss"] >= 2:
                t["status"] = "removed"
                if t.get("issue"):
                    issue_comment(cfg, t["issue"], "🗑️ Sludinājums vairs nav pieejams ss.lv "
                                  "(iespējams, pārdots vai dzēsts).")
                    notify(cfg, "🗑️ Monitorētais sludinājums dzēsts",
                           f"{t.get('label') or ''}\nPēdējā cena: {eur(t.get('price'))}\n{full_url(key)}")
                    close_issue(cfg, t["issue"])
                    t["issue"] = None


def write_tracked_md(cfg, state, path):
    rows = []
    for key, t in state["tracked"].items():
        if t["status"] in ("stopped", "ignored", "expired"):
            continue
        rows.append((key, t))
    status_order = {"active": 0, "removed": 1, "expired": 2}
    rows.sort(key=lambda r: (0 if r[1].get("issue") else 1,
                             status_order.get(r[1]["status"], 3),
                             r[1].get("price") or 1e12))
    lines = ["# Sekotie sludinājumi", "",
             f"Atjaunināts: {datetime.now(timezone.utc).strftime('%Y-%m-%d %H:%M')} UTC  ",
             "👀 = monitorēts (Issue) · ⭐ = vēlamā sērija · 🎯 = līdz mērķa cenai · "
             "Saite **Monitorēt** atver jaunu Issue (nospied *Submit new issue*).", "",
             "| | Cena | Izmaiņa | Dzīvoklis | Kopš | Vēsture | |",
             "|---|---|---|---|---|---|---|"]
    for key, t in rows:
        p, fp = t.get("price"), t.get("first_price")
        ch = ""
        if p is not None and fp and abs(p - fp) >= 1:
            ch = f"{'📉' if p < fp else '📈'} {eur(p - fp)} ({(p - fp) / fp * 100:.1f}%)"
        mark = ("👀" if t.get("issue") else "") + badges(cfg, t.get("series"), p).strip()
        if t["status"] == "removed":
            mark += " 🗑️"
        elif t["status"] == "expired":
            mark += " ⏸️"
        hist = " → ".join(eur(h[1]) for h in t.get("history", [])[-6:])
        since = datetime.fromtimestamp(t["added"], timezone.utc).strftime("%Y-%m-%d")
        if t.get("issue"):
            act = f"[#{t['issue']}](../../issues/{t['issue']})"
        else:
            wl = watch_link(cfg, key, f"{eur(p)} {t.get('label') or ''}")
            act = f"[Monitorēt]({wl})" if wl and t["status"] == "active" else ""
        label = (t.get("label") or key.rsplit("/", 1)[-1]).replace("|", "/")
        lines.append(f"| {mark} | **{eur(p)}** | {ch} | [{label}]({full_url(key)}) | "
                     f"{since} | {hist} | {act} |")
    if not rows:
        lines.append("| | | | (pagaidām nekā) | | | |")
    path.write_text("\n".join(lines) + "\n", encoding="utf-8")


def apply_env(cfg):
    n = cfg.setdefault("notify", {})
    if os.environ.get("NTFY_TOPIC"):
        n.setdefault("ntfy", {})["topic"] = os.environ["NTFY_TOPIC"]
    if os.environ.get("TELEGRAM_BOT_TOKEN"):
        n.setdefault("telegram", {})["bot_token"] = os.environ["TELEGRAM_BOT_TOKEN"]
    if os.environ.get("TELEGRAM_CHAT_ID"):
        n.setdefault("telegram", {})["chat_id"] = os.environ["TELEGRAM_CHAT_ID"]


def main():
    ap = argparse.ArgumentParser(description="ss.lv sludinājumu monitors")
    ap.add_argument("--config", default=str(HERE / "config.json"))
    ap.add_argument("--once", action="store_true")
    ap.add_argument("--test-notify", action="store_true")
    ap.add_argument("--notify-existing", action="store_true")
    args = ap.parse_args()

    cfg_path = Path(args.config).resolve()
    cfg = json.loads(cfg_path.read_text(encoding="utf-8"))
    apply_env(cfg)
    if args.test_notify:
        notify(cfg, "ss.lv monitors: tests", "Ja redzi šo, paziņojumi strādā! 🎉", BASE)
        return

    state_path = cfg_path.parent / "state.json"
    state = load_state(state_path)
    if os.environ.get("DEMO") == "1":
        for key, t in state["tracked"].items():
            if t["status"] in ("active", "ignored", "expired"):
                lbl = f"{eur(t.get('price'))} {t.get('label') or ''}"
                notify(cfg, f"🏠 (TESTS) {lbl}",
                       "Izmēģini pogas šim īstajam sludinājumam.",
                       click=full_url(key),
                       actions=ad_buttons(cfg, key, lbl, watched=bool(t.get("issue"))))
                break
        return
    interval = max(int(cfg.get("interval_minutes", 10)), 3) * 60
    while True:
        fast = os.environ.get("GITHUB_EVENT_NAME") == "issues"
        if not fast:
            run_searches(cfg, state, args.notify_existing)
        sync_issues(cfg, state)
        check_prices(cfg, state, only_new=fast)
        save_state(state_path, state)
        write_tracked_md(cfg, state, cfg_path.parent / "TRACKED.md")
        args.notify_existing = False
        if args.once:
            break
        time.sleep(interval)


if __name__ == "__main__":
    try:
        main()
    except KeyboardInterrupt:
        print("\nApturēts.")
