#!/usr/bin/env python3
"""
Aktien-Alarm
============
Überwacht Aktienkurse (per ISIN) und schickt eine E-Mail, sobald ein
eingestellter Kurs unterschritten wird.

Start:   python aktien_alarm.py
Danach öffnet sich automatisch http://localhost:8765 im Browser.

Benötigt nur Python 3 (keine zusätzlichen Pakete).
Kursdaten: Yahoo Finance (kostenlos, ca. 15 Min. verzögert je nach Börse).
"""

import json
import os
import smtplib
import ssl
import sys
import threading
import time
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
            "intervall_minuten": 15,
        },
        "alarme": [],
        "letzte_pruefung": None,
        "letzter_fehler": None,
    }


def laden():
    if not os.path.exists(DATEI):
        return standard_daten()
    with open(DATEI, "r", encoding="utf-8") as f:
        daten = json.load(f)
    basis = standard_daten()
    basis["einstellungen"].update(daten.get("einstellungen", {}))
    daten["einstellungen"] = basis["einstellungen"]
    daten.setdefault("alarme", [])
    daten.setdefault("letzte_pruefung", None)
    daten.setdefault("letzter_fehler", None)
    return daten


def speichern(daten):
    tmp = DATEI + ".tmp"
    with open(tmp, "w", encoding="utf-8") as f:
        json.dump(daten, f, ensure_ascii=False, indent=2)
    os.replace(tmp, DATEI)


def jetzt():
    return datetime.now().strftime("%d.%m.%Y %H:%M")


# ---------------------------------------------------------------- Kurse

def http_json(url):
    req = urllib.request.Request(url, headers={"User-Agent": USER_AGENT, "Accept": "application/json"})
    with urllib.request.urlopen(req, timeout=20) as antwort:
        return json.loads(antwort.read().decode("utf-8"))


# Bevorzugte Handelsplätze: zuerst Xetra, dann Frankfurt, deutsche Börsen, dann der Rest.
BOERSEN_RANG = {"GER": 0, "FRA": 1, "STU": 2, "MUN": 3, "DUS": 4, "BER": 5, "HAM": 6, "HAN": 7}


def isin_aufloesen(isin):
    """Sucht zu einer ISIN die passenden Börsenkürzel bei Yahoo Finance.
    Gibt eine Liste von {symbol, name, boerse} zurück (beste Wahl zuerst)."""
    if TESTKURSE is not None:
        return [{"symbol": isin, "name": "Testaktie " + isin, "boerse": "TEST"}]
    url = (
        "https://query2.finance.yahoo.com/v1/finance/search?"
        + urllib.parse.urlencode({"q": isin, "quotesCount": 10, "newsCount": 0, "listsCount": 0})
    )
    treffer = []
    for q in http_json(url).get("quotes", []):
        if not q.get("symbol"):
            continue
        treffer.append({
            "symbol": q["symbol"],
            "name": q.get("longname") or q.get("shortname") or q["symbol"],
            "boerse": q.get("exchDisp") or q.get("exchange") or "",
            "_rang": BOERSEN_RANG.get(q.get("exchange"), 50),
        })
    treffer.sort(key=lambda t: t["_rang"])
    for t in treffer:
        t.pop("_rang")
    return treffer


def kurs_holen(symbol):
    """Aktueller Kurs + Währung für ein Yahoo-Symbol."""
    if TESTKURSE is not None:
        return float(TESTKURSE[symbol]), "EUR"
    url = "https://query1.finance.yahoo.com/v8/finance/chart/" + urllib.parse.quote(symbol) + "?range=1d&interval=5m"
    daten = http_json(url)
    ergebnis = (daten.get("chart") or {}).get("result") or []
    if not ergebnis:
        raise RuntimeError("Kein Kurs für " + symbol + " gefunden")
    meta = ergebnis[0]["meta"]
    kurs = meta.get("regularMarketPrice")
    if kurs is None:
        raise RuntimeError("Kein Kurs für " + symbol + " gefunden")
    waehrung = meta.get("currency") or ""
    # Londoner Kurse kommen in Pence (GBp) – in Pfund umrechnen
    if waehrung == "GBp":
        kurs, waehrung = kurs / 100.0, "GBP"
    return float(kurs), waehrung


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


def zahl(x):
    return f"{x:,.2f}".replace(",", "X").replace(".", ",").replace("X", ".")


# ---------------------------------------------------------------- Prüfung

def alle_pruefen():
    """Holt alle Kurse und verschickt fällige Benachrichtigungen."""
    with sperre:
        daten = laden()
    fehler = []
    for alarm in daten["alarme"]:
        try:
            kurs, waehrung = kurs_holen(alarm["symbol"])
            alarm["kurs"] = kurs
            alarm["waehrung"] = waehrung
            alarm["kurs_zeit"] = jetzt()
            alarm["fehler"] = None
        except Exception as e:  # noqa: BLE001
            alarm["fehler"] = str(e)
            fehler.append(f"{alarm['name']}: {e}")
            continue

        if alarm["aktiv"] and not alarm["ausgeloest"] and kurs < alarm["grenze"]:
            text = (
                f"Die Aktie {alarm['name']} ist unter Ihren Grenzkurs gefallen.\n\n"
                f"ISIN:          {alarm['isin']}\n"
                f"Aktueller Kurs: {zahl(kurs)} {waehrung}\n"
                f"Ihr Grenzkurs:  {zahl(alarm['grenze'])} {waehrung}\n"
                f"Zeitpunkt:      {jetzt()}\n\n"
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


def hintergrund_schleife():
    while True:
        try:
            alle_pruefen()
        except Exception as e:  # noqa: BLE001
            print("Fehler bei der Prüfung:", e)
        with sperre:
            minuten = max(1, int(laden()["einstellungen"].get("intervall_minuten") or 15))
        pruef_signal.wait(minuten * 60)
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
                treffer = isin_aufloesen(isin)
                if not treffer:
                    return self.senden(404, {"fehler": "Zu dieser ISIN wurde nichts gefunden."})
                kurs, waehrung = kurs_holen(treffer[0]["symbol"])
                return self.senden(200, {"treffer": treffer, "kurs": kurs, "waehrung": waehrung})
            except Exception as e:  # noqa: BLE001
                return self.senden(502, {"fehler": "Abfrage fehlgeschlagen: " + str(e)})
        if self.path.startswith("/api/kurs?"):
            symbol = urllib.parse.parse_qs(urllib.parse.urlparse(self.path).query).get("symbol", [""])[0].strip()
            try:
                kurs, waehrung = kurs_holen(symbol)
                return self.senden(200, {"kurs": kurs, "waehrung": waehrung})
            except Exception as e:  # noqa: BLE001
                return self.senden(502, {"fehler": "Abfrage fehlgeschlagen: " + str(e)})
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
            symbol = str(k.get("symbol", "")).strip()
            try:
                grenze = float(str(k.get("grenze", "")).replace(",", "."))
            except ValueError:
                return self.senden(400, {"fehler": "Bitte einen gültigen Kurs eingeben."})
            if len(isin) != 12 or not symbol:
                return self.senden(400, {"fehler": "Bitte zuerst eine gültige ISIN suchen."})
            with sperre:
                daten = laden()
                daten["alarme"].append({
                    "id": uuid.uuid4().hex[:10],
                    "isin": isin,
                    "symbol": symbol,
                    "name": str(k.get("name") or isin),
                    "boerse": str(k.get("boerse") or ""),
                    "grenze": grenze,
                    "aktiv": True,
                    "ausgeloest": False,
                    "kurs": k.get("kurs"),
                    "waehrung": k.get("waehrung"),
                    "kurs_zeit": jetzt() if k.get("kurs") is not None else None,
                })
                speichern(daten)
            pruef_signal.set()
            return self.senden(200, {"ok": True})

        if self.path == "/api/alarm/aendern":
            with sperre:
                daten = laden()
                for a in daten["alarme"]:
                    if a["id"] == k.get("id"):
                        if "grenze" in k:
                            try:
                                a["grenze"] = float(str(k["grenze"]).replace(",", "."))
                            except ValueError:
                                return self.senden(400, {"fehler": "Ungültiger Kurs."})
                            a["ausgeloest"] = False
                        if "aktiv" in k:
                            a["aktiv"] = bool(k["aktiv"])
                        if k.get("zuruecksetzen"):
                            a["ausgeloest"] = False
                speichern(daten)
            pruef_signal.set()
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
