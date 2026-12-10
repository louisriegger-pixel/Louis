#!/usr/bin/env python3
"""
Aktien-Alarm
============
Überwacht Aktien-, ETF- und Fondskurse (per ISIN) und schickt eine E-Mail,
sobald ein eingestellter Kurs unterschritten wird.

Start:   python aktien_alarm.py
Danach öffnet sich automatisch http://localhost:8765 im Browser.

Benötigt nur Python 3 (keine zusätzlichen Pakete).
Kursdaten: onvista (alle deutschen Börsenplätze in Euro, nahezu live),
ersatzweise Yahoo Finance.
"""

import json
import os
import smtplib
import ssl
import sys
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
import uuid
import webbrowser
from datetime import date, datetime, timedelta
from email.message import EmailMessage
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

PORT = 8765
BASIS = os.path.dirname(os.path.abspath(__file__))
DATEI = os.path.join(BASIS, "daten.json")
HTML_DATEI = os.path.join(BASIS, "oberflaeche.html")
USER_AGENT = (
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
    "(KHTML, like Gecko) Chrome/120.0 Safari/537.36"
)

# Simulierte Kurse zum Testen ohne Internet: AKTIEN_ALARM_TESTKURSE='{"ISIN": 12.3}'
TESTKURSE = json.loads(os.environ.get("AKTIEN_ALARM_TESTKURSE", "null") or "null")
TESTHISTORIE = {}  # nur für Tests: ISIN -> [(datum, tagestief, schlusskurs), ...]

# Alarm-Arten: fester Grenzkurs oder neues Tief über einen Zeitraum
TIEF_ARTEN = {      # Name, Zeitraum in Kalendertagen
    "tief1j": ("1-Jahres-Tief", 365),
    "tief2j": ("2-Jahres-Tief", 730),
}
LINIEN_ARTEN = {    # gleitender Durchschnitt: Name, Anzahl Schlusskurse (Handelstage)
    "gd100": ("100-Tage-Linie", 100),
    "gd200": ("200-Tage-Linie", 200),
}
VERLAUF_ARTEN = {**TIEF_ARTEN, **LINIEN_ARTEN}   # brauchen den Kursverlauf
WIEDER_SCHARF = 1.01  # Linien-Alarm wird wieder aktiv, wenn der Kurs 1 % über der Linie liegt

sperre = threading.Lock()
pruef_signal = threading.Event()


# ---------------------------------------------------------------- Daten

def standard_daten():
    return {
        "einstellungen": {
            "smtp_server": "smtp.gmail.com",
            "smtp_port": 465,
            "absender": "",
            "passwort": "",
            "empfaenger": "",
            "modus": "intervall",      # "intervall" oder "taeglich"
            "intervall_minuten": 15,
            "uhrzeit": "10:00",
            "nur_werktags": True,
        },
        "alarme": [],
        "letzte_pruefung": None,
        "letzter_tageslauf": None,
        "letzter_fehler": None,
    }


def laden():
    basis = standard_daten()
    if not os.path.exists(DATEI):
        return basis
    with open(DATEI, "r", encoding="utf-8") as f:
        daten = json.load(f)
    basis["einstellungen"].update(daten.get("einstellungen", {}))
    daten["einstellungen"] = basis["einstellungen"]
    for k, v in basis.items():
        daten.setdefault(k, v)
    return daten


def speichern(daten):
    tmp = DATEI + ".tmp"
    with open(tmp, "w", encoding="utf-8") as f:
        json.dump(daten, f, ensure_ascii=False, indent=2)
    os.replace(tmp, DATEI)


def jetzt():
    return datetime.now().strftime("%d.%m.%Y %H:%M")


def zeit_lesbar(iso):
    """'2026-12-10T09:24:09.203+00:00' -> '10.12. 10:24' (lokale Zeit)."""
    if not iso:
        return None
    try:
        return datetime.fromisoformat(iso).astimezone().strftime("%d.%m. %H:%M")
    except ValueError:
        return None


# ---------------------------------------------------------------- Kurse

def http_json(url):
    req = urllib.request.Request(url, headers={"User-Agent": USER_AGENT, "Accept": "application/json"})
    with urllib.request.urlopen(req, timeout=20) as antwort:
        return json.loads(antwort.read().decode("utf-8"))


# --- onvista: findet ISINs direkt und liefert alle Börsenplätze (Xetra, Tradegate, L&S, ...)
#     Begrenzt die Anfragen pro Sekunde, daher kurze Pausen zwischen den Abfragen.

ONVISTA = "https://api.onvista.de/api/v1/"
_onvista_sperre = threading.Lock()
_onvista_letzte = 0.0
ONVISTA_PAUSE = 2.5  # Sekunden zwischen zwei Anfragen


def onvista_json(pfad):
    global _onvista_letzte
    with _onvista_sperre:
        for versuch in range(4):
            warte = _onvista_letzte + ONVISTA_PAUSE - time.time()
            if warte > 0:
                time.sleep(warte)
            try:
                d = http_json(ONVISTA + pfad)
                zu_viele = isinstance(d, dict) and d.get("statusCode") == 429
            except urllib.error.HTTPError as e:
                if e.code == 404:
                    _onvista_letzte = time.time()
                    raise RuntimeError("bei onvista nicht gefunden") from None
                if e.code != 429:
                    raise
                zu_viele = True
            _onvista_letzte = time.time()
            if not zu_viele:
                if isinstance(d, dict) and d.get("errorMessage"):
                    raise RuntimeError("onvista: " + d["errorMessage"])
                return d
            time.sleep(8 * (versuch + 1))
        raise RuntimeError("onvista: zu viele Anfragen – bitte später erneut versuchen")


# Reihenfolge der Handelsplätze (Euro zuerst; Tradegate ist bei onvista fast live, Xetra ~15 Min. verzögert)
MARKT_RANG = {"_GAT": 0, "_GER": 1, "_LSX": 2, "_TRO": 3, "_FRA": 4, "_STU": 5, "@_BBF": 6, "_MUN": 7}


def onvista_suchen(isin):
    d = onvista_json("instruments/search/facet?" + urllib.parse.urlencode({"searchValue": isin}))
    for facette in d.get("facets") or []:
        for r in facette.get("results") or []:
            if r.get("entityType") and r.get("entityValue"):
                return r["entityType"], str(r["entityValue"]), r.get("name") or isin
    return None


def onvista_maerkte(typ, wert):
    """Alle Börsenplätze mit letztem Kurs für ein onvista-Instrument."""
    d = onvista_json(f"instruments/{urllib.parse.quote(typ)}/{urllib.parse.quote(wert)}/snapshot")
    quellen = [d.get("quote")] + ((d.get("quoteList") or {}).get("list") or [])
    maerkte = []
    for q in quellen:
        if not q or q.get("last") is None:
            continue
        m = q.get("market") or {}
        code = m.get("codeMarket") or m.get("name") or "?"
        if any(x["code"] == code for x in maerkte):
            continue
        maerkte.append({
            "code": code,
            "boerse": m.get("name") or code,
            "kurs": float(q["last"]),
            "waehrung": q.get("isoCurrency") or "",
            "zeit": zeit_lesbar(q.get("datetimeLast")),
        })
    maerkte.sort(key=lambda x: (x["waehrung"] != "EUR", MARKT_RANG.get(x["code"], 50)))
    instrument = d.get("instrument") or {}
    return instrument.get("name"), maerkte, instrument.get("symbol") or ""


# --- Yahoo Finance (Ersatz, falls onvista nichts findet)

def yahoo_kurs(symbol):
    url = "https://query1.finance.yahoo.com/v8/finance/chart/" + urllib.parse.quote(symbol) + "?range=1d&interval=5m"
    ergebnis = (http_json(url).get("chart") or {}).get("result") or []
    if not ergebnis or ergebnis[0]["meta"].get("regularMarketPrice") is None:
        raise RuntimeError("Kein Kurs für " + symbol + " gefunden")
    meta = ergebnis[0]["meta"]
    kurs, waehrung = float(meta["regularMarketPrice"]), meta.get("currency") or ""
    if waehrung == "GBp":  # Londoner Kurse in Pence -> Pfund
        kurs, waehrung = kurs / 100.0, "GBP"
    zeit = datetime.fromtimestamp(meta["regularMarketTime"]).strftime("%d.%m. %H:%M") if meta.get("regularMarketTime") else None
    return kurs, waehrung, zeit


def yahoo_suchen(isin):
    url = "https://query2.finance.yahoo.com/v1/finance/search?" + urllib.parse.urlencode(
        {"q": isin, "quotesCount": 10, "newsCount": 0, "listsCount": 0})
    name, maerkte = None, []
    for q in http_json(url).get("quotes", [])[:5]:
        if not q.get("symbol"):
            continue
        try:
            kurs, waehrung, zeit = yahoo_kurs(q["symbol"])
        except Exception:  # noqa: BLE001
            continue
        name = name or q.get("longname") or q.get("shortname")
        maerkte.append({"code": q["symbol"], "boerse": f"{q.get('exchDisp') or q.get('exchange')} ({q['symbol']})",
                        "kurs": kurs, "waehrung": waehrung, "zeit": zeit})
    maerkte.sort(key=lambda x: x["waehrung"] != "EUR")
    return name, maerkte


# --- gemeinsame Schnittstelle

def isin_suchen(isin):
    """Liefert {name, quelle, typ, wert, maerkte:[...]} oder wirft einen Fehler."""
    if TESTKURSE is not None:
        if isin not in TESTKURSE:
            raise RuntimeError("Zu dieser ISIN wurde nichts gefunden.")
        return {"name": "Testaktie " + isin, "quelle": "test", "typ": "", "wert": isin,
                "maerkte": [{"code": "TEST", "boerse": "Testbörse", "kurs": TESTKURSE[isin], "waehrung": "EUR", "zeit": None}]}
    fehler = []
    try:
        treffer = onvista_suchen(isin)
        if treffer:
            typ, wert, name = treffer
            name2, maerkte, symbol = onvista_maerkte(typ, wert)
            if maerkte:
                return {"name": name2 or name, "quelle": "onvista", "typ": typ, "wert": wert,
                        "symbol": symbol, "maerkte": maerkte}
    except Exception as e:  # noqa: BLE001
        fehler.append(str(e))
    try:
        name, maerkte = yahoo_suchen(isin)
        if maerkte:
            return {"name": name or isin, "quelle": "yahoo", "typ": "", "wert": "", "maerkte": maerkte}
    except Exception as e:  # noqa: BLE001
        fehler.append("Yahoo: " + str(e))
    raise RuntimeError("Zu dieser ISIN wurde nichts gefunden." + (" (" + "; ".join(fehler) + ")" if fehler else ""))


def kurs_fuer_alarm(alarm, cache):
    """Aktueller (kurs, waehrung, zeit) für einen gespeicherten Alarm."""
    quelle = alarm.get("quelle") or "yahoo"
    if quelle == "test":
        return float(TESTKURSE[alarm["isin"]]), "EUR", None
    if quelle == "onvista":
        schluessel = (alarm["typ"], alarm["wert"])
        if schluessel not in cache:
            cache[schluessel] = onvista_maerkte(*schluessel)[1]
        for m in cache[schluessel]:
            if m["code"] == alarm["markt"]:
                return m["kurs"], m["waehrung"], m["zeit"]
        raise RuntimeError(f"Kein Kurs am Handelsplatz {alarm.get('boerse')} gefunden")
    return yahoo_kurs(alarm.get("markt") or alarm["symbol"])


# ---------------------------------------------------------------- Kursverlauf (für Tief-Alarme)
#  onvista gibt den Verlauf nicht an Programme heraus, daher Tagestiefs von Yahoo Finance
#  (bei deutschen Börsenplätzen der Xetra-Verlauf).

YAHOO_SUFFIX = {"_GER": ".DE", "_FRA": ".F", "_STU": ".SG", "_MUN": ".MU", "_DUS": ".DU",
                "_BER": ".BE", "_HAM": ".HM", "_HAN": ".HA"}


def yahoo_historie(symbol):
    """Kursverlauf der letzten 2 Jahre: ([(datum, tagestief, schlusskurs), ...], waehrung, letzter_kurs)."""
    if symbol.startswith("TEST:"):
        return TESTHISTORIE[symbol[5:]], "EUR", None
    url = "https://query1.finance.yahoo.com/v8/finance/chart/" + urllib.parse.quote(symbol) + "?range=2y&interval=1d"
    ergebnis = (http_json(url).get("chart") or {}).get("result") or []
    if not ergebnis:
        raise RuntimeError("Kein Kursverlauf für " + symbol)
    r = ergebnis[0]
    meta = r.get("meta") or {}
    waehrung, faktor = meta.get("currency") or "", 1.0
    if waehrung == "GBp":
        waehrung, faktor = "GBP", 0.01
    q = ((r.get("indicators") or {}).get("quote") or [{}])[0]
    hist = [(date.fromtimestamp(t), l * faktor, c * faktor)
            for t, l, c in zip(r.get("timestamp") or [], q.get("low") or [], q.get("close") or [])
            if l is not None and c is not None]
    letzter = meta.get("regularMarketPrice")
    return hist, waehrung, (letzter * faktor if letzter is not None else None)


def openfigi_xetra(isin):
    req = urllib.request.Request(
        "https://api.openfigi.com/v3/mapping",
        data=json.dumps([{"idType": "ID_ISIN", "idValue": isin, "exchCode": "GY"}]).encode(),
        headers={"Content-Type": "application/json", "User-Agent": USER_AGENT})
    with urllib.request.urlopen(req, timeout=20) as antwort:
        daten = json.loads(antwort.read().decode("utf-8"))
    return [x["ticker"] + ".DE" for x in (daten[0].get("data") or []) if x.get("ticker")]


def hist_symbol_finden(isin, quelle, markt, symbol, waehrung, kurs):
    """Sucht das Yahoo-Kürzel, dessen Kursverlauf zur gewählten Aktie passt."""
    if quelle == "test":
        return "TEST:" + isin
    if quelle != "onvista":
        kandidaten = [markt]
    else:
        kandidaten = []
        if symbol:
            if YAHOO_SUFFIX.get(markt):
                kandidaten.append(symbol + YAHOO_SUFFIX[markt])
            kandidaten += [symbol + ".DE", symbol + ".F"]
        try:
            url = "https://query2.finance.yahoo.com/v1/finance/search?" + urllib.parse.urlencode(
                {"q": isin, "quotesCount": 10, "newsCount": 0, "listsCount": 0})
            kandidaten += [q["symbol"] for q in http_json(url).get("quotes", []) if q.get("symbol")]
        except Exception:  # noqa: BLE001
            pass
        try:
            kandidaten += openfigi_xetra(isin)
        except Exception:  # noqa: BLE001
            pass
    geprueft = set()
    for s in kandidaten:
        if s in geprueft:
            continue
        geprueft.add(s)
        try:
            hist, w, letzter = yahoo_historie(s)
        except Exception:  # noqa: BLE001
            continue
        if w != waehrung or len(hist) < 20:
            continue
        # Sicherheitsprüfung: Kurs muss zum aktuellen Kurs passen (sonst falsches Wertpapier)
        if kurs and letzter and abs(letzter / kurs - 1) > 0.15:
            continue
        return s
    raise RuntimeError("Für dieses Wertpapier wurde kein Kursverlauf gefunden – "
                       "Tief- und Linien-Alarme sind hier leider nicht möglich, nur ein fester Grenzkurs.")


_hist_cache = {}


def grenze_ermitteln(hist_symbol, art):
    """Aktuelle Grenze für Tief- und Linien-Alarme: (wert, datum des Tiefs oder None).
    Der heutige Tag zählt nicht mit – verglichen wird der aktuelle Kurs mit der Vergangenheit."""
    heute = date.today()
    if (hist_symbol, heute) not in _hist_cache:
        _hist_cache[(hist_symbol, heute)] = yahoo_historie(hist_symbol)[0]
    vergangen = [x for x in _hist_cache[(hist_symbol, heute)] if x[0] < heute]
    if art in LINIEN_ARTEN:
        anzahl = LINIEN_ARTEN[art][1]
        if len(vergangen) < anzahl:
            raise RuntimeError(f"zu wenig Kursverlauf ({len(vergangen)} von {anzahl} Tagen)")
        schluss = [x[2] for x in vergangen[-anzahl:]]
        return sum(schluss) / anzahl, None
    ab = heute - timedelta(days=TIEF_ARTEN[art][1])
    fenster = [x for x in vergangen if x[0] >= ab]
    if not fenster:
        raise RuntimeError("Kein Kursverlauf vorhanden")
    datum, tief, _ = min(fenster, key=lambda x: x[1])
    return tief, datum


# ---------------------------------------------------------------- E-Mail

def mail_senden(einst, betreff, text):
    if not einst.get("absender") or not einst.get("passwort"):
        raise RuntimeError("E-Mail-Einstellungen sind unvollständig (Absender/Passwort fehlen).")
    nachricht = EmailMessage()
    nachricht["Subject"] = betreff
    nachricht["From"] = einst["absender"]
    nachricht["To"] = einst.get("empfaenger") or einst["absender"]
    nachricht.set_content(text)

    server, port = einst["smtp_server"], int(einst["smtp_port"])
    kontext = ssl.create_default_context()
    if port == 465:
        with smtplib.SMTP_SSL(server, port, context=kontext, timeout=30) as s:
            s.login(einst["absender"], einst["passwort"])
            s.send_message(nachricht)
    else:
        with smtplib.SMTP(server, port, timeout=30) as s:
            s.starttls(context=kontext)
            s.login(einst["absender"], einst["passwort"])
            s.send_message(nachricht)


def kurs_lesen(text):
    """'1.234,50' / '95,5' / '95.5' -> float"""
    t = str(text).strip().replace(" ", "")
    if "," in t:
        t = t.replace(".", "").replace(",", ".")
    return float(t)


def zahl(x):
    return f"{x:,.2f}".replace(",", "X").replace(".", ",").replace("X", ".")


# ---------------------------------------------------------------- Prüfung

pruef_sperre = threading.Lock()  # nie zwei Prüfungen gleichzeitig


def alle_pruefen():
    """Holt alle Kurse und verschickt fällige Benachrichtigungen."""
    with pruef_sperre:
        _alle_pruefen()


def _alle_pruefen():
    with sperre:
        daten = laden()
    fehler, cache = [], {}
    for alarm in daten["alarme"]:
        try:
            kurs, waehrung, zeit = kurs_fuer_alarm(alarm, cache)
            alarm.update(kurs=kurs, waehrung=waehrung, kurs_zeit=zeit or jetzt(), fehler=None)
        except Exception as e:  # noqa: BLE001
            alarm["fehler"] = str(e)
            fehler.append(f"{alarm['name']}: {e}")
            continue

        art = alarm.get("art") or "kurs"
        if art in VERLAUF_ARTEN:
            try:
                wert, datum = grenze_ermitteln(alarm["hist_symbol"], art)
                alarm.update(grenze=wert, tief_datum=datum.strftime("%d.%m.%Y") if datum else None)
            except Exception as e:  # noqa: BLE001
                alarm["fehler"] = f"{VERLAUF_ARTEN[art][0]} konnte nicht berechnet werden: {e}"
                fehler.append(f"{alarm['name']}: {alarm['fehler']}")
                continue
        # Linien-Alarm: automatisch wieder scharf, sobald der Kurs wieder über der Linie liegt
        if art in LINIEN_ARTEN and alarm["ausgeloest"] and kurs > alarm["grenze"] * WIEDER_SCHARF:
            alarm["ausgeloest"], alarm["ausgeloest_zeit"] = False, None

        if alarm["aktiv"] and not alarm["ausgeloest"] and alarm.get("grenze") is not None and kurs < alarm["grenze"]:
            if art in LINIEN_ARTEN:
                bezeichnung, anzahl = LINIEN_ARTEN[art]
                einleitung = f"Die Aktie {alarm['name']} liegt jetzt unter ihrer {bezeichnung}."
                grenzzeile = (f"{bezeichnung}: {zahl(alarm['grenze'])} {waehrung} "
                              f"(Durchschnitt der letzten {anzahl} Schlusskurse)")
                betreff = f"Kursalarm: {alarm['name']} unter {bezeichnung}"
            elif art in TIEF_ARTEN:
                bezeichnung = TIEF_ARTEN[art][0]
                einleitung = f"Die Aktie {alarm['name']} ist auf ein neues {bezeichnung} gefallen."
                grenzzeile = f"Bisheriges {bezeichnung}: {zahl(alarm['grenze'])} {waehrung} (vom {alarm['tief_datum']})"
                betreff = f"Kursalarm: {alarm['name']} – neues {bezeichnung}"
            else:
                einleitung = f"Die Aktie {alarm['name']} ist unter Ihren Grenzkurs gefallen."
                grenzzeile = f"Ihr Grenzkurs:  {zahl(alarm['grenze'])} {waehrung}"
                betreff = f"Kursalarm: {alarm['name']} unter {zahl(alarm['grenze'])} {waehrung}"
            text = (
                f"{einleitung}\n\n"
                f"ISIN:           {alarm['isin']}\n"
                f"Börse:          {alarm.get('boerse') or '-'}\n"
                f"Aktueller Kurs: {zahl(kurs)} {waehrung}\n"
                f"{grenzzeile}\n"
                f"Kurs vom:       {zeit or jetzt()}\n\n"
                f"– Aktien-Alarm"
            )
            try:
                mail_senden(daten["einstellungen"], betreff, text)
                alarm["ausgeloest"] = True
                alarm["ausgeloest_zeit"] = jetzt()
                print(f"[{jetzt()}] E-Mail gesendet: {alarm['name']} bei {kurs}")
            except Exception as e:  # noqa: BLE001
                alarm["fehler"] = "E-Mail konnte nicht gesendet werden: " + str(e)
                fehler.append(alarm["fehler"])

    # Nur Kursfelder zurückschreiben – zwischenzeitliche Änderungen in der Oberfläche bleiben erhalten
    with sperre:
        aktuell = laden()
        nach_id = {a["id"]: a for a in daten["alarme"]}
        for a in aktuell["alarme"]:
            neu = nach_id.get(a["id"])
            if neu:
                felder = ["kurs", "waehrung", "kurs_zeit", "fehler", "ausgeloest", "ausgeloest_zeit"]
                if (a.get("art") or "kurs") in VERLAUF_ARTEN:
                    felder += ["grenze", "tief_datum"]
                for feld in felder:
                    if feld in neu:
                        a[feld] = neu[feld]
        aktuell["letzte_pruefung"] = jetzt()
        aktuell["letzter_fehler"] = "; ".join(fehler) or None
        speichern(aktuell)


def faellig(daten, letzte_auto):
    """Entscheidet, ob jetzt automatisch geprüft werden soll."""
    e = daten["einstellungen"]
    jetzt_dt = datetime.now()
    if e.get("nur_werktags") and jetzt_dt.weekday() >= 5:
        return False
    if e.get("modus") == "taeglich":
        try:
            h, m = (int(x) for x in str(e.get("uhrzeit") or "10:00").split(":")[:2])
        except ValueError:
            h, m = 10, 0
        schon_heute = daten.get("letzter_tageslauf") == jetzt_dt.date().isoformat()
        return not schon_heute and (jetzt_dt.hour, jetzt_dt.minute) >= (h, m)
    minuten = max(1, int(e.get("intervall_minuten") or 15))
    return time.time() - letzte_auto >= minuten * 60


def hintergrund_schleife():
    letzte_auto = 0.0
    while True:
        try:
            with sperre:
                daten = laden()
            if faellig(daten, letzte_auto):
                letzte_auto = time.time()
                alle_pruefen()
                if daten["einstellungen"].get("modus") == "taeglich":
                    with sperre:
                        d = laden()
                        d["letzter_tageslauf"] = datetime.now().date().isoformat()
                        speichern(d)
        except Exception as e:  # noqa: BLE001
            print("Fehler bei der Prüfung:", e)
        pruef_signal.wait(30)
        pruef_signal.clear()


# ---------------------------------------------------------------- Webserver

class Handler(BaseHTTPRequestHandler):
    def log_message(self, *args):
        pass  # Konsole sauber halten

    def senden(self, status, inhalt, typ="application/json; charset=utf-8"):
        if not isinstance(inhalt, bytes):
            inhalt = json.dumps(inhalt, ensure_ascii=False).encode("utf-8")
        self.send_response(status)
        self.send_header("Content-Type", typ)
        self.send_header("Content-Length", str(len(inhalt)))
        self.send_header("Cache-Control", "no-store")
        self.end_headers()
        self.wfile.write(inhalt)

    def koerper(self):
        laenge = int(self.headers.get("Content-Length") or 0)
        return json.loads(self.rfile.read(laenge) or b"{}")

    def oeffentlich(self, daten):
        d = json.loads(json.dumps(daten))
        d["einstellungen"]["passwort_gesetzt"] = bool(d["einstellungen"].pop("passwort", ""))
        return d

    def do_GET(self):
        if self.path in ("/", "/index.html"):
            with open(HTML_DATEI, "rb") as f:
                return self.senden(200, f.read(), "text/html; charset=utf-8")
        if self.path == "/api/daten":
            with sperre:
                return self.senden(200, self.oeffentlich(laden()))
        if self.path.startswith("/api/suche?"):
            isin = urllib.parse.parse_qs(urllib.parse.urlparse(self.path).query).get("isin", [""])[0].strip().upper()
            try:
                return self.senden(200, isin_suchen(isin))
            except Exception as e:  # noqa: BLE001
                return self.senden(404, {"fehler": str(e)})
        self.senden(404, {"fehler": "Nicht gefunden"})

    def do_POST(self):
        # Schutz: nur Anfragen von der eigenen Seite annehmen
        herkunft = self.headers.get("Origin")
        if herkunft and herkunft not in (f"http://localhost:{PORT}", f"http://127.0.0.1:{PORT}"):
            return self.senden(403, {"fehler": "Nicht erlaubt"})
        try:
            k = self.koerper()
        except Exception:  # noqa: BLE001
            return self.senden(400, {"fehler": "Ungültige Anfrage"})

        if self.path == "/api/alarm":
            isin = str(k.get("isin", "")).strip().upper()
            markt = str(k.get("markt", "")).strip()
            arten = [a for a in k.get("arten", ["kurs"]) if a == "kurs" or a in VERLAUF_ARTEN]
            if len(isin) != 12 or not markt:
                return self.senden(400, {"fehler": "Bitte zuerst eine gültige ISIN suchen."})
            if not arten:
                return self.senden(400, {"fehler": "Bitte mindestens eine Benachrichtigung auswählen."})
            grenze = None
            if "kurs" in arten:
                try:
                    grenze = kurs_lesen(k.get("grenze", ""))
                except ValueError:
                    return self.senden(400, {"fehler": "Bitte einen gültigen Kurs eingeben."})
            basis = {
                "isin": isin,
                "name": str(k.get("name") or isin),
                "quelle": str(k.get("quelle") or "yahoo"),
                "typ": str(k.get("typ") or ""),
                "wert": str(k.get("wert") or ""),
                "markt": markt,
                "boerse": str(k.get("boerse") or ""),
                "aktiv": True,
                "ausgeloest": False,
                "kurs": k.get("kurs"),
                "waehrung": k.get("waehrung"),
                "kurs_zeit": k.get("zeit") or jetzt(),
            }
            neue = []
            if any(a in VERLAUF_ARTEN for a in arten):
                try:
                    hist_symbol = hist_symbol_finden(isin, basis["quelle"], markt, str(k.get("symbol") or ""),
                                                     basis["waehrung"], basis["kurs"])
                except Exception as e:  # noqa: BLE001
                    return self.senden(400, {"fehler": str(e)})
            for art in arten:
                alarm = dict(basis, id=uuid.uuid4().hex[:10], art=art, grenze=grenze)
                if art in VERLAUF_ARTEN:
                    try:
                        wert, datum = grenze_ermitteln(hist_symbol, art)
                    except Exception as e:  # noqa: BLE001
                        return self.senden(400, {"fehler": f"{VERLAUF_ARTEN[art][0]} konnte nicht berechnet werden: {e}"})
                    alarm.update(hist_symbol=hist_symbol, grenze=wert,
                                 tief_datum=datum.strftime("%d.%m.%Y") if datum else None)
                neue.append(alarm)
            with sperre:
                daten = laden()
                daten["alarme"].extend(neue)
                speichern(daten)
            # sofort prüfen, falls der Kurs schon jetzt darunter liegt
            threading.Thread(target=alle_pruefen, daemon=True).start()
            return self.senden(200, {"ok": True, "anzahl": len(neue)})

        if self.path == "/api/alarm/aendern":
            with sperre:
                daten = laden()
                for a in daten["alarme"]:
                    if a["id"] == k.get("id"):
                        if "grenze" in k and (a.get("art") or "kurs") == "kurs":
                            try:
                                a["grenze"] = kurs_lesen(k["grenze"])
                            except ValueError:
                                return self.senden(400, {"fehler": "Ungültiger Kurs."})
                            a["ausgeloest"] = False
                        if "aktiv" in k:
                            a["aktiv"] = bool(k["aktiv"])
                        if k.get("zuruecksetzen"):
                            a["ausgeloest"] = False
                speichern(daten)
            return self.senden(200, {"ok": True})

        if self.path == "/api/alarm/loeschen":
            with sperre:
                daten = laden()
                daten["alarme"] = [a for a in daten["alarme"] if a["id"] != k.get("id")]
                speichern(daten)
            return self.senden(200, {"ok": True})

        if self.path == "/api/einstellungen":
            with sperre:
                daten = laden()
                e = daten["einstellungen"]
                for feld in ("smtp_server", "absender", "empfaenger"):
                    if feld in k:
                        e[feld] = str(k[feld]).strip()
                for feld in ("smtp_port", "intervall_minuten"):
                    if feld in k:
                        try:
                            e[feld] = max(1, int(k[feld]))
                        except ValueError:
                            return self.senden(400, {"fehler": f"Ungültiger Wert für {feld}."})
                if k.get("modus") in ("intervall", "taeglich"):
                    if k["modus"] != e.get("modus") or k.get("uhrzeit") != e.get("uhrzeit"):
                        daten["letzter_tageslauf"] = None
                    e["modus"] = k["modus"]
                if "uhrzeit" in k:
                    try:
                        h, m = (int(x) for x in str(k["uhrzeit"]).split(":")[:2])
                        e["uhrzeit"] = f"{h:02d}:{m:02d}"
                    except ValueError:
                        return self.senden(400, {"fehler": "Ungültige Uhrzeit."})
                if "nur_werktags" in k:
                    e["nur_werktags"] = bool(k["nur_werktags"])
                if k.get("passwort"):
                    e["passwort"] = str(k["passwort"]).replace(" ", "")
                speichern(daten)
            pruef_signal.set()
            return self.senden(200, {"ok": True})

        if self.path == "/api/testmail":
            with sperre:
                einst = laden()["einstellungen"]
            try:
                mail_senden(einst, "Aktien-Alarm: Test-E-Mail",
                            "Das hat geklappt! Aktien-Alarm kann Ihnen E-Mails schicken.\n\n– Aktien-Alarm")
                return self.senden(200, {"ok": True})
            except Exception as e:  # noqa: BLE001
                return self.senden(502, {"fehler": str(e)})

        if self.path == "/api/jetzt-pruefen":
            alle_pruefen()
            return self.senden(200, {"ok": True})

        self.senden(404, {"fehler": "Nicht gefunden"})


def main():
    if hasattr(sys.stdout, "reconfigure"):
        sys.stdout.reconfigure(encoding="utf-8", errors="replace")
    server = ThreadingHTTPServer(("127.0.0.1", PORT), Handler)
    threading.Thread(target=hintergrund_schleife, daemon=True).start()
    adresse = f"http://localhost:{PORT}"
    print("Aktien-Alarm läuft:", adresse)
    print("Dieses Fenster geöffnet lassen. Beenden mit Strg+C.")
    if "--kein-browser" not in sys.argv:
        threading.Timer(1.0, lambda: webbrowser.open(adresse)).start()
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        print("\nBeendet.")


if __name__ == "__main__":
    main()
