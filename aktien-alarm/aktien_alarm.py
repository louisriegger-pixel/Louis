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
from datetime import datetime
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
    return (d.get("instrument") or {}).get("name"), maerkte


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
            name2, maerkte = onvista_maerkte(typ, wert)
            if maerkte:
                return {"name": name2 or name, "quelle": "onvista", "typ": typ, "wert": wert, "maerkte": maerkte}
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

        if alarm["aktiv"] and not alarm["ausgeloest"] and kurs < alarm["grenze"]:
            text = (
                f"Die Aktie {alarm['name']} ist unter Ihren Grenzkurs gefallen.\n\n"
                f"ISIN:           {alarm['isin']}\n"
                f"Börse:          {alarm.get('boerse') or '-'}\n"
                f"Aktueller Kurs: {zahl(kurs)} {waehrung}\n"
                f"Ihr Grenzkurs:  {zahl(alarm['grenze'])} {waehrung}\n"
                f"Kurs vom:       {zeit or jetzt()}\n\n"
                f"– Aktien-Alarm"
            )
            try:
                mail_senden(daten["einstellungen"], f"Kursalarm: {alarm['name']} unter {zahl(alarm['grenze'])} {waehrung}", text)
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
                for feld in ("kurs", "waehrung", "kurs_zeit", "fehler", "ausgeloest", "ausgeloest_zeit"):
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
            try:
                grenze = kurs_lesen(k.get("grenze", ""))
            except ValueError:
                return self.senden(400, {"fehler": "Bitte einen gültigen Kurs eingeben."})
            if len(isin) != 12 or not markt:
                return self.senden(400, {"fehler": "Bitte zuerst eine gültige ISIN suchen."})
            with sperre:
                daten = laden()
                daten["alarme"].append({
                    "id": uuid.uuid4().hex[:10],
                    "isin": isin,
                    "name": str(k.get("name") or isin),
                    "quelle": str(k.get("quelle") or "yahoo"),
                    "typ": str(k.get("typ") or ""),
                    "wert": str(k.get("wert") or ""),
                    "markt": markt,
                    "boerse": str(k.get("boerse") or ""),
                    "grenze": grenze,
                    "aktiv": True,
                    "ausgeloest": False,
                    "kurs": k.get("kurs"),
                    "waehrung": k.get("waehrung"),
                    "kurs_zeit": k.get("zeit") or jetzt(),
                })
                speichern(daten)
            # sofort prüfen, falls der Kurs schon jetzt unter der Grenze liegt
            threading.Thread(target=alle_pruefen, daemon=True).start()
            return self.senden(200, {"ok": True})

        if self.path == "/api/alarm/aendern":
            with sperre:
                daten = laden()
                for a in daten["alarme"]:
                    if a["id"] == k.get("id"):
                        if "grenze" in k:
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
