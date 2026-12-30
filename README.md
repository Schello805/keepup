# KeepUp

[![CI](https://github.com/Schello805/keepup/actions/workflows/ci.yml/badge.svg)](https://github.com/Schello805/keepup/actions/workflows/ci.yml)

KeepUp ist eine leichtgewichtige, mobile-optimierte Self-Hosted-Monitoring-App für den lokalen Betrieb. Sie überwacht HTTP(S)-Ziele, TCP-Ports und die Erreichbarkeit von Geräten per Ping und verschickt bei Statusänderungen Benachrichtigungen über Telegram, ntfy oder SMTP.
Das gesamte Projekt wurde mittels VibeCoding erstellt und gepflegt. Ich freue mich über Feedback von Usern und / oder professionellen Entwicklern. 

Die App setzt auf:

- `FastAPI` für Backend und UI-Routing
- `SQLite` als portable lokale Datenbank
- `APScheduler` für zeitgesteuerte Checks
- `httpx` für asynchrone HTTP-Checks
- `Tailwind CSS` und `HTMX` für die Weboberfläche

## Schnellinstallation mit einem Befehl

Für eine **Neuinstallation auf Debian, Ubuntu oder Raspberry Pi OS mit systemd** den folgenden Einzeiler im Terminal ausführen. Benötigt werden Python 3.11 oder neuer, Internetzugang und ein Benutzer mit `sudo`-Rechten.

```bash
sudo bash -c 'set -e; apt-get update && apt-get install -y git python3 python3-venv python3-pip iputils-ping libcap2-bin && git clone https://github.com/Schello805/keepup.git /opt/keepup && /opt/keepup/scripts/install_keepup.sh'
```

Der Befehl installiert die Systempakete, lädt KeepUp nach `/opt/keepup`, richtet die Python-Umgebung und den Dienstbenutzer `keepup` ein und startet den Dienst `keepup.service`. Der Dienst startet künftig automatisch beim Booten. Node.js und npm sind für die Installation nicht erforderlich; das fertige CSS ist enthalten.

Anschließend im Browser **`http://DEINE-SERVER-IP:8000`** öffnen und die ersten Monitore sowie Benachrichtigungen einrichten. Die Status-Wall ist unter `http://DEINE-SERVER-IP:8000/wall` erreichbar.

Der Einzeiler setzt voraus, dass `/opt/keepup` noch nicht existiert. Für eine bestehende Installation stattdessen das Update-Skript verwenden:

```bash
sudo /opt/keepup/scripts/update_keepup.sh
```

Bei einer Root-Shell kann das führende `sudo` entfallen. Für macOS oder einen Betrieb ohne systemd siehe die Abschnitte zur lokalen Entwicklung und zum Betrieb ohne systemd weiter unten.

## Funktionen

- HTTP/S-, Ping- und TCP-Port-Monitore
- Monitor-Abhängigkeiten mit Unterdrückung von Folgealarmen
- Monitore direkt auf der Karte duplizieren
- Kombinierte PING-/HTTP/S-Monitore mit getrenntem Ping-Ziel
- Modus `PING oder HTTP`: DOWN wird erst gemeldet, wenn beide Prüfwege fehlschlagen
- Modus `PING + HTTP`: DOWN wird gemeldet, sobald einer der beiden Prüfwege fehlschlägt
- Benachrichtigungen bei Statusänderungen per Telegram, ntfy und SMTP
- Bestätigte DOWN-/UP-Logik mit Schwellwerten
- Flapping-Erkennung
- Incident-Timeline
- Mehrere Gruppen/Kategorien pro Monitor mit Dashboard-Filter und Gruppenstatus
- Kompakter JSON-Export und -Import für Konfiguration und aktuelle Historie
- Mobile-First-Dashboard mit Live-Updates
- Atomare, versionierte Dashboard-Snapshots für konsistente Karten und Zähler
- Live-Statuswechsel per Server-Sent Events (SSE)
- Animierte bestätigte Statuswechsel
- Gruppen-Dashboard mit Verfügbarkeit und langsamstem Monitor
- Fokusmodus für einzelne Monitore
- Vollbild-Status-Wall unter `/wall` mit drei wählbaren Informationsdichten für Tablet, Wanddisplay und Kioskmodus
- Optionales heutiges Wetter ausschließlich in der Status-Wall für einen frei wählbaren Ort über Open-Meteo, ohne API-Schlüssel und mit lokalem 15-Minuten-Cache
- Optionaler dezenter Browser-Sound bei bestätigtem Ausfall oder Recovery
- Im Hintergrund vorgeladene und serverseitig zwischengespeicherte Kartendetails für sofortiges Umdrehen und weniger Datenbankabfragen
- Nicht blockierende Snapshot-Caches: Dashboard und Status-Wall bleiben auch während eines Neuaufbaus erreichbar
- Nach einem Browser-Update wird automatisch ein JSON-Backup heruntergeladen und anschließend das Dashboard neu geladen
- Separate Einstellungsseite
- Testversand für Telegram, ntfy und SMTP
- In-App-Update-Prüfung
- Automatische GitHub-CI für Python-Checks, Unit-Tests, Dependency-Checks und CSS-Build
- Changelog-Seite aus den letzten GitHub-/Git-Commits mit verständlichen Änderungstexten

## Monitore einrichten

**Gerät auswählen.** Beim Anlegen und Bearbeiten findest du unter dem Ziel die **Gerätevorschläge**. Suche nach Name, DNS-Name oder IP. Ein Klick ersetzt das Ziel und lässt deinen Anzeigenamen unverändert. Bei HTTP/S setzt KeepUp `https://` vor die Adresse. Ergänze bei Bedarf den Pfad oder ändere das Protokoll. Bei TCP bleibt ein eingetragener Port erhalten.

KeepUp zeigt zuerst weitere Geräte aus der lokalen IPv4-Nachbartabelle (ARP) des Servers an, danach die gespeicherten Monitorziele. **Aktualisieren** liest die Tabelle erneut ein. Sie enthält nur Geräte, die der Server im selben Netz kennt. In einem Container oder einem anderen Subnetz kann die Liste daher kurz sein. KeepUp führt keinen Netzwerkscan aus. Wer Zugriff auf KeepUp hat, kann die Vorschläge sehen.

Beim Öffnen der Vorschläge fragt KeepUp die DNS-Namen neuer Geräte zuerst ab (Reverse DNS). Sobald ein Name vorliegt, steht er über der IP-Adresse. Die Liste zeigt an, welche Abfragen noch laufen und für welche Geräte kein Name gefunden wurde. Grün markierte Geräte mit **✓ Monitor** sind bereits eingerichtet. DNS-Namen erscheinen auch unter **Abhängig von** und auf den Monitorkarten. Du kannst im Dashboard danach suchen.

Wenn die Namensauflösung des Servers für eine lokale IP keinen Namen liefert, versucht KeepUp unter Linux zusätzlich mDNS über Avahi, sofern der Dienst läuft und `/usr/bin/avahi-resolve-address` installiert ist. Ohne Antwort bleibt die IP sichtbar. KeepUp speichert Namen für 15 Minuten und fehlende Einträge für 2 Minuten im Arbeitsspeicher. Mit **Aktualisieren** kannst du fehlende Namen bereits nach 5 Sekunden erneut abfragen.

**TCP-Port prüfen.** Wähle als Typ **TCP-Port** und trage Host und Port zusammen ins Zielfeld ein, etwa `nas.local:22`, `192.168.1.20:1883` oder `[::1]:443`. KeepUp öffnet eine TCP-Verbindung und schließt sie direkt wieder. Ein erfolgreicher Check zeigt, dass der Port Verbindungen annimmt. Für eine Prüfung der Webantwort oder ihres Inhalts verwende HTTP/S.

**Abhängigkeiten festlegen.** Wähle beim Anlegen oder Bearbeiten unter **Abhängig von** einen übergeordneten Monitor. Zum Beispiel kann Nextcloud vom NAS und das NAS vom Router abhängen. Ist der Router bestätigt DOWN, prüft KeepUp die abhängigen Dienste weiter und protokolliert Ausfälle. Die Router-Meldung nennt die Zahl der aktiven abhängigen Monitore. Deren Folgealarme und die zugehörigen Entwarnungen entfallen.

Bleibt ein Dienst nach der Rückkehr der übergeordneten Monitore offline, meldet KeepUp den Ausfall beim nächsten fehlgeschlagenen Check einmalig. Pausierte Monitore unterdrücken selbst keine Alarme. Beim Löschen eines Monitors werden direkte Abhängigkeiten von ihm aufgehoben. Das Sammelmeldungs-Fenster hilft, wenn der untergeordnete Dienst vor dem Router ausfällt. Ohne Sammelfenster können bereits versandte Meldungen nicht zurückgenommen werden.

**Monitor duplizieren.** Klicke neben dem Stift auf das Symbol mit den zwei überlappenden Quadraten. Die Vorlage übernimmt die Prüfeinstellungen, Gruppen und die Abhängigkeit. Passe Name und Ziel an und wähle **Kopie speichern**. Der neue Monitor startet aktiv mit eigener Historie.

## Live-Status-Wall

Die Live-Status-Wall ist eine kompakte Vollbildansicht für Wandmonitore, Tablets und zentrale Statusbildschirme. Du öffnest sie über den Button `Status-Wall` im Dashboard oder direkt unter:

```text
http://DEINE-KEEPUP-IP:8000/wall
```

Die Status-Wall bietet:

- Live-Kennzahlen für `UP`, `DOWN` und offene Zustände
- farblich eindeutig erkennbare Monitor-Karten mit den letzten Checks
- Gruppenübersicht für die eingerichteten Kategorien
- drei Informationsdichten: `Kompakt`, `Standard` und `Details`
- Vollbildmodus für einen aufgeräumten Kiosk- oder Wandbetrieb
- optionales Tageswetter für den in den Einstellungen hinterlegten Ort
- optionalen Browser-Sound bei bestätigten Ausfällen und Recoveries
- flackerfreie Aktualisierung bestehender Karten ohne kompletten Seitenneuaufbau

Die gewählte Kartengröße und der Soundstatus werden lokal im jeweiligen Browser gespeichert. Der Sound lässt sich direkt über das Lautsprecher-Symbol ein- und ausschalten. Ein Klick auf das KeepUp-Logo oder den Button `Dashboard` führt zurück zur normalen Dashboard-Ansicht.

Für das Wetter trägst du unter `Einstellungen → Allgemein → Wetter-Ort` einen Ort ein. Die Daten stammen von Open-Meteo, benötigen keinen API-Schlüssel und werden von KeepUp 15 Minuten zwischengespeichert. Ohne eingetragenen Ort bleibt die Wetteranzeige vollständig ausgeblendet.

## Intervall-Logik

KeepUp unterstützt jetzt drei Ebenen für Prüfintervalle:

- Pro Monitor:
  Jeder Monitor hat weiterhin sein eigenes Feld `Intervall (Sekunden)`.
- Standard-Intervall für neue Monitore:
  In den Einstellungen unter `Allgemein` kannst du festlegen, welcher Wert beim Anlegen neuer Monitore vorausgefüllt wird.
- Globales Intervall für alle Monitore:
  Ebenfalls unter `Allgemein` kannst du optional ein zentrales Override setzen.

Wichtig:

- `0` beim globalen Intervall bedeutet: kein Override
- ab `10` Sekunden erzwingt das globale Intervall denselben Takt für alle aktiven Monitore
- auf den Monitor-Karten wird immer das aktuell effektive Intervall angezeigt

## Projektstruktur

- `main.py`
  FastAPI-App, Routen, HTML-Rendering und Orchestrierung
- `keepup_cache.py`
  Zentraler, threadsicherer Cache für Dashboard, Snapshot und Status-Wall
- `keepup_formatting.py`
  Gemeinsame Datums-, Zeit- und Größenformatierung
- `keepup_models.py`
  Typisierte API-Antwortmodelle für Health- und Readiness-Endpunkte
- `keepup_repository.py`
  Abgrenzung der Monitor-Lese- und Schreibzugriffe von HTTP-Routen und UI-Logik
- `keepup_monitor_service.py`
  Koordiniert Monitor-Persistenz, Scheduler, Cache-Invalidierung und Hintergrundchecks
- `keepup_routes_system.py`
  Eigenständiger FastAPI-Router für Health- und Readiness-Endpunkte
- `keepup_migrations.py`
  Sequenzieller, idempotenter Runner für versionierte Datenbankmigrationen
- `keepup_observability.py`
  Laufzeitmessung mit `Server-Timing` und Warnungen bei langsamen Requests
- `keepup_system.py`
  Gecachte CPU-, RAM- und Netzwerkmetriken des Hosts
- `monitor.py`
  Check-Logik, Scheduler-Anbindung, Notifications
- `database.py`
  SQLite-Schema, CRUD, Incident- und Backup-Funktionen
- `templates/`
  Jinja2-Templates für Dashboard, Settings und Incidents
- `static/`
  Lokale statische Assets wie Logo, Favicon, CSS und HTMX
- `scripts/`
  Install-, Update- und Service-Hilfsskripte

Jede HTTP-Antwort enthält einen `Server-Timing`-Header mit der serverseitigen Laufzeit. Requests ab 750 ms protokolliert KeepUp zusätzlich als `slow_request` im Service-Log. So lassen sich Engpässe gezielt mit `journalctl -u keepup.service` untersuchen, ohne dauerhaft ausführliches Debug-Logging einzuschalten.

Dashboard-Basisfunktionen wie Browserzustand, Karten-Sortierung, Sounds, Netzwerkfehler-Erkennung und sicheres HTML-Escaping liegen in `static/dashboard-core.js`. Die CI prüft dieses Modul syntaktisch. Zusätzlich schützen Integrationstests den vollständigen Monitor-Lebenszyklus und feste Performance-Budgets die Cache- und Ladepfade vor unbemerkten Regressionen.

## Lokale Entwicklung

Virtuelle Umgebung anlegen und Abhängigkeiten installieren:

```bash
python3 -m venv .venv
source .venv/bin/activate
pip install -r requirements.txt
npm install
```

Frontend-CSS lokal bauen:

```bash
npm run build:css
```

App lokal starten:

```bash
uvicorn main:app --host 127.0.0.1 --port 8000 --reload
```

Danach ist die Oberfläche unter [http://127.0.0.1:8000](http://127.0.0.1:8000) erreichbar.

## Produktiver Betrieb per systemd

Für Debian-/Ubuntu-ähnliche Systeme liegen Hilfsskripte im Repo:

- `scripts/install_keepup.sh`
  Erstinstallation
- `scripts/check_and_configure.sh`
  Prüft Umgebung und schreibt/aktualisiert die `systemd`-Unit
- `scripts/update_keepup.sh`
  Holt Updates und führt die Konfigurationsprüfung erneut aus

Beispiel:

```bash
sudo ./scripts/install_keepup.sh
```

Danach den Service prüfen:

```bash
sudo systemctl status keepup.service
sudo journalctl -u keepup.service -f
```

## Betrieb ohne systemd

Für einen einfachen Testbetrieb:

```bash
source .venv/bin/activate
uvicorn main:app --host 0.0.0.0 --port 8000
```

Oder im Hintergrund mit `tmux` bzw. `nohup`.

## Backup und Restore

In den Einstellungen kannst du:

- die komplette Konfiguration als JSON exportieren
- eine JSON-Datei wieder importieren

Der Export enthält:

- Monitore
- Monitor-Kategorien/Gruppen einschließlich Mehrfachzuordnung und Monitor-Abhängigkeiten
- Einstellungen
- Checks der letzten 24 Stunden
- Incidents der letzten 24 Stunden sowie weiterhin offene Incidents

Telegram Bot Token, ntfy Token, ntfy Passwort und SMTP-Passwort werden aus Sicherheitsgründen nicht in den JSON-Export geschrieben. Nach einer Migration musst du diese Felder in den Einstellungen neu eintragen.

Dadurch bleiben Backups auch bei vielen Monitoren handlich. Beim Import wird dieselbe Begrenzung auf ältere Backups angewandt. Zusätzlich akzeptiert KeepUp standardmäßig maximal 25 MB große Importdateien. Bei Bedarf kannst du den Wert über `KEEPUP_MAX_IMPORT_MB` anpassen.

## Benachrichtigungen

Telegram, ntfy und SMTP werden nur bei echten Statuswechseln ausgelöst, nicht bei jedem einzelnen Check.

Zusätzlich gibt es:

- Testversand für Telegram
- Testversand für ntfy
- Testversand für SMTP
- Sammelmeldungs-Fenster für mehrere Statusänderungen

## Raspberry Pi

KeepUp läuft grundsätzlich auch auf einem Raspberry Pi, besonders gut für lokale Heimnetz-Setups. Je schwächer die Hardware, desto wichtiger werden sinnvolle Intervalle und knappe Timeouts.

### Raspberry Pi 3B

Praxisnahe Empfehlung:

- etwa `10 bis 30` Monitore
- bevorzugt `60s` Intervall oder mehr
- Dashboard-Refresh eher `15s` bis `30s`
- Timeout eher `3s` bis `5s`
- `Retries` eher `0` oder `1`
- bei HTTP möglichst `HEAD` statt `GET`

Weniger empfehlenswert auf einem Pi 3B:

- viele Monitore mit `10s`-Intervallen
- viele hängende HTTP-Ziele gleichzeitig
- sehr große Historie plus aggressive Live-Refresh-Werte

### Raspberry Pi 4 / 5

Auf einem Pi 4 oder Pi 5 ist KeepUp deutlich entspannter zu betreiben. Dort sind auch größere Setups realistisch, zum Beispiel:

- `30 bis 60+` Monitore
- oft problemlos `30s` bis `60s` Intervall
- UI-Refresh meist `10s` bis `15s`

### Allgemeine Empfehlung für Raspberry Pi

Für einen stabilen Betrieb auf Pi-Systemen:

- gute SD-Karte verwenden, besser A2-Klasse
- wenn möglich SSD statt SD-Karte nutzen
- HTTP-Timeouts knapp halten
- globale Intervalle nicht unnötig aggressiv setzen
- Incident- und Check-Historie regelmäßig bereinigen lassen

Ein guter Startwert für einen Pi 3B ist zum Beispiel:

- `20` Monitore
- `60s` Prüfintervall
- `15s` Dashboard-Refresh
- `4s` Timeout
- `1` Retry
- `HEAD` für einfache Web-Erreichbarkeitschecks

## Performance-Hinweise

KeepUp ist für lokale Self-Hosted-Umgebungen optimiert. Für gute Reaktionszeiten bei vielen Monitoren gelten diese Empfehlungen:

- Intervall pro Monitor eher `60s` oder mehr
- `HEAD` statt `GET`, wenn möglich
- `Retries` niedrig halten
- Timeout eher knapp setzen, z. B. `3s` bis `5s`
- auf schwacher Hardware lieber weniger aggressive Live-Refresh-Intervalle nutzen

## Troubleshooting

- Service startet nicht:
  `sudo journalctl -u keepup.service -n 200`
- UI zeigt alte Version:
  Dienst wirklich neu starten, nicht nur den Browser reloaden
- Permission-Probleme:
  Besitzrechte des Projektverzeichnisses und der Datenbank prüfen
- Import-/Update-Probleme:
  Logs des Services und Browser-Konsole prüfen
- Backup zu groß:
  KeepUp exportiert nur 24 Stunden Check-/Incident-Historie. Wenn du ältere Fremd- oder Legacy-Backups importierst, begrenze die Datei oder erhöhe `KEEPUP_MAX_IMPORT_MB` bewusst.

## Screenshot

<img width="1238" height="787" alt="KeepUp Screenshot" src="https://github.com/user-attachments/assets/7ec23fc3-0afb-4380-becc-e7786fe682e0" />

<img width="1239" height="866" alt="Bildschirmfoto 2026-06-03 um 19 09 58" src="https://github.com/user-attachments/assets/5de61e8d-37ca-42a8-994f-230c5dd9e051" />

<img width="1231" height="890" alt="Bildschirmfoto 2026-06-03 um 19 10 15" src="https://github.com/user-attachments/assets/4ca0e012-04b3-492c-bcc1-1c4035362d35" />

<img width="1259" height="574" alt="Bildschirmfoto 2026-06-03 um 19 10 47" src="https://github.com/user-attachments/assets/b695cd33-5061-4032-b37b-ba987483dd61" />
