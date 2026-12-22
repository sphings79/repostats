<div align="center">

<img src="assets/banner.svg" alt="Repo Stats — selbst gehostetes Dashboard für GitHub-Statistiken" width="100%">

# Repo Stats

**Ein selbst gehostetes Dashboard für alles, was GitHub über die eigenen Repositories weiß — und für die Zahlen, die es nach zwei Wochen wegwirft.**

*[English version](README.md)*

[![Image](https://github.com/sphings79/repostats/actions/workflows/docker.yml/badge.svg)](https://github.com/sphings79/repostats/actions/workflows/docker.yml)
[![Check](https://github.com/sphings79/repostats/actions/workflows/check.yml/badge.svg)](https://github.com/sphings79/repostats/actions/workflows/check.yml)
[![Container](https://img.shields.io/badge/ghcr.io-repostats-41BDF5?logo=docker&logoColor=white)](https://github.com/sphings79/repostats/pkgs/container/repostats)
[![Lizenz](https://img.shields.io/badge/Lizenz-AGPL--3.0-3DDC97)](LICENSE)
[![Sterne](https://img.shields.io/github/stars/sphings79/repostats?color=FFC107)](https://github.com/sphings79/repostats/stargazers)

</div>

---

GitHub zeigt den Verkehr pro Repository, für vierzehn Tage, ein Repository nach
dem anderen. Es gibt keine Übersicht über mehrere, keine Historie und nirgends
eine Download-Zahl. **Repo Stats sammelt alles in einer SQLite-Datei und
zeichnet es** — selbst gehostet, in einem Container, im eigenen Netz.

<div align="center">

<img src="assets/overview.svg" alt="Die Übersicht: Kacheln für Sterne, Besucher, Clones und Installationen, ein Verkehrsdiagramm und eine sortierbare Tabelle" width="100%">

</div>

## Inhalt

- [Wozu das gut ist](#wozu-das-gut-ist)
- [Was drin steht](#was-drin-steht)
- [Betrieb](#betrieb)
- [Einstellungen](#einstellungen)
- [Benachrichtigungen](#benachrichtigungen)
- [Hinter einem Reverse Proxy](#hinter-einem-reverse-proxy)
- [Wie es arbeitet](#wie-es-arbeitet)
- [Fragen](#fragen)
- [Mitmachen](#mitmachen)

## Wozu das gut ist

**GitHub löscht die Verkehrsdaten nach vierzehn Tagen.** Aufrufe, eindeutige
Besucher, Clones, Herkunft — weg, ohne Möglichkeit sie zurückzuholen. Wer
wissen will, ob der Beitrag von letztem Monat tatsächlich jemanden gebracht
hat, findet die Antwort nicht mehr vor.

**Es gibt keine Sicht über mehrere Repositories.** Bei fünfzig Repositories
heißt „woher kommen meine Besucher" fünfzig Mal Insights öffnen.

**Release-Downloads zeigt GitHub gar nicht.** Die Zahl wird pro Datei geführt
und in der Oberfläche nirgends angezeigt.

Ein täglicher Sammellauf löst alle drei Punkte. Jeder Lauf liefert das
komplette Vierzehn-Tage-Fenster — Ausfälle unter zwei Wochen heilen sich damit
von selbst.

## Was drin steht

**Über das Konto** — Sterne, Forks, Beobachter, offene Issues,
Release-Downloads, Besucher und Clones über alle verfolgten Repositories, woher
die Besucher kommen und wie sich das über die Zeit bewegt.

**Pro Repository** — dieselben Zahlen im Detail, dazu Mitwirkende, Commits,
offene und gemergte Pull Requests, Erfolgsquote und Dauer der CI-Läufe, die
meistbesuchten Seiten, Downloads je Release-Datei und die offenen Issues samt
Links.

**Issues und Pull Requests zum Abarbeiten** — die Listen zeigen, wer dran ist
(*Du bist dran*, *Warte auf andere*), was sich seit dem letzten Markieren als
gesehen geändert hat (neu, neue Kommentare, Labels hinzugefügt oder entfernt,
Entwurf bereit, geschlossen oder gemergt) und wie lange etwas auf dich wartet.
Einträge lassen sich als gesehen markieren und dauerhaft oder bis zur nächsten
Aktivität ausblenden; auch ganze Repositories und Labels können draußen
bleiben. Bots und Entwürfe sind niemandes Zug. Ein Kommentar von deinem Login
(und weiteren Logins unter *Verwaltung*) zählt als deiner. Das Lesen der
Kommentare kostet ein bis drei API-Aufrufe je Eintrag, und nur für Einträge,
die seit dem letzten Lauf angefasst wurden.

**Eine Sternkurve bis zum ersten Stern**, rekonstruiert aus den Zeitstempeln
der einzelnen Stargazer — die Historie steht also schon nach dem ersten Lauf
zur Verfügung, statt bei null anzufangen.

**Für Home-Assistant-Integrationen** die Installationszahl von
`analytics.home-assistant.io`, aufgeteilt nach Version: Eine Integrations-Domain
gehört allen, die sie ausliefern, und gezählt werden nur die Versionen, die aus
dem eigenen Repository stammen. Wechselt die
Integration ihre Domain, kommen die Installationen auf der alten hinzu.

Jede Kachel öffnet eine Aufschlüsselung, aus welchen Repositories die Zahl
besteht, und jede trägt eine Erklärung, was sie tatsächlich zählt — denn
„2.592 Clones" heißt meistens: die eigene CI, nicht Menschen.

## Betrieb

```bash
git clone https://github.com/sphings79/repostats.git
cd repostats
cp .env.example .env     # Token und Konto eintragen
docker compose up -d
```

Dann `http://<host>:8377` öffnen. Beim ersten Aufruf fragt das Dashboard nach
Benutzername und Passwort — dieses Konto ist von da an die Anmeldung. Unter
*Verwaltung* die Repositories auswählen und *Jetzt alles sammeln* drücken.

Das Image wird für **amd64 und arm64** veröffentlicht, auf dem eigenen Host
wird also nichts kompiliert. Die Daten liegen als eine SQLite-Datei in einem
Volume — ein Backup ist eine Dateikopie.

## Einstellungen

| Variable | Vorgabe | Bedeutung |
|---|---|---|
| `GITHUB_TOKEN` | — | Persönliches Zugriffstoken, erforderlich |
| `GITHUB_LOGIN` | — | Das Konto, das gesammelt wird, erforderlich |
| `GITHUB_TOKEN_STARS` | — | Klassisches Token mit `public_repo`, für die Sternhistorie |
| `PORT` | `8377` | Port auf dem Host |
| `FULL_RUN_HOUR` | `4` | Stunde (UTC) des täglichen Komplettlaufs |
| `QUICK_RUN_MINUTES` | `60` | Wie oft die günstigen Zähler aktualisiert werden |

**Das Token braucht die passenden Rechte**, und eines davon übersieht man
leicht:

- Fein granuliert: Lesezugriff auf **Administration** (das schaltet die
  Verkehrszahlen frei), Contents, Issues, Metadata, Pull requests und Actions
  für die CI-Zahlen.
- Klassisch: der Scope `repo`.

**Die Anmeldung wird im Browser eingerichtet, nicht über die Umgebung.** Beim
ersten Start gibt es noch kein Konto, und jeder Aufruf landet auf einer
Einrichtungsseite — diesen Schritt also direkt nach `docker compose up`
erledigen: Bis dahin legt das Konto an, wer den Port zuerst erreicht. Hier
stehen die privaten Repositories, und im Container liegt ein Token, das sie
alle lesen kann. Benutzername und Passwort lassen sich später unter *Konto*
ändern.

**Passwort vergessen?** Konto verwerfen und neu einrichten:

```bash
docker compose exec repostats python -c "import sqlite3; c = sqlite3.connect('/data/repostats.db'); c.execute('DELETE FROM account'); c.commit()"
```

**Die Sternhistorie braucht ein zweites Token.** GitHub weist fein granulierte
Tokens am Stargazer-Endpunkt ab, über REST wie über GraphQL, und anonym gibt es
dort nichts. `GITHUB_TOKEN_STARS` nimmt ein klassisches Token mit
`public_repo`; getrennt gehalten heißt: Das Haupttoken braucht nirgends
Schreibrechte. Ohne das Token beginnt die Sternkurve beim ersten Sammellauf.

### Verwaltungsseite

Das Folgende stellst du im Browser ein, nicht über Umgebungsvariablen:

- **Abruf** — wie oft offene Issues und Pull Requests geholt werden: von alle 15
  oder 30 Minuten bis täglich (Vorgabe: der tägliche volle Lauf). Ein Abruf
  dazwischen liest nur die beiden Listen je Repository mit offenen Einträgen,
  nicht die Such-API.
- **Veränderung** — das kleine Plus und Minus an Kacheln, Listen und
  Release-Dateien ein- oder ausblenden und festlegen, womit verglichen wird: mit
  dem letzten Besuch (Vorgabe), mit vor 24 Stunden, 7 oder 30 Tagen. Die festen
  Zeiträume werden aus dem gespeicherten Verlauf gerechnet und hängen nicht vom
  Gerät ab. Bei Release-Dateien beginnt dieser Verlauf mit dem ersten Lauf nach
  dem Update.
- **Topics ausblenden** — Repositories mit einem dieser Topics fehlen in den
  Listen für Issues und Pull Requests (und bleiben bei Benachrichtigungen still).
  Summen und Diagramme bleiben unberührt. Die Topic-Auswahlen haben ein
  Suchfeld.

## Benachrichtigungen

Die Seite *Benachrichtigungen* meldet, wenn etwas einen Blick braucht: ein neues
offenes Issue, ein neuer offener Pull Request (Bots lassen sich ausnehmen), ein
fehlgeschlagener Abruf, ein fehlgeschlagenes Senden an MQTT und die Entwarnung,
wenn das wieder läuft. Zwei weitere sind aus, bis du sie einschaltest: eine
Antwort auf ein Issue oder einen Pull Request von dir, und ein Eintrag, der
länger als die eingestellte Zahl Tage auf deine Antwort wartet (einmal gemeldet).
Ausgeblendete Einträge bleiben still.

Pull Requests zeigen außerdem den Stand der Checks, das Review-Ergebnis und
einen Merge-Konflikt. Home Assistant bekommt drei weitere Sensoren je Repository
und insgesamt: Einträge, die auf dich warten, Einträge, die auf andere warten,
und neue oder aktualisierte Einträge. Sie werden nach jedem Abruf veröffentlicht.

Kanäle: **Telegram** (Einrichtung in [docs/TELEGRAM.de.md](docs/TELEGRAM.de.md)),
**Pushover**, **Home Assistant** (`notify`-Dienst, langlebiges Token) und ein
**Webhook** (JSON oder Klartext). Es wird nichts gesendet, bevor du es einschaltest
und einen Kanal einträgst; der Hauptschalter ist eine Pause-Taste.

- Was beim Einschalten schon offen ist, und was ein neu verfolgtes Repository
  schon mitbringt, wird nicht gemeldet. Mehr als 5 neue Einträge in einem Abruf
  kommen als eine Sammelnachricht. Repositories mit einem unter *Verwaltung*
  ausgeblendeten Topic bleiben still.
- Eine Nachricht, die nicht zugestellt werden kann, wartet in einer Warteschlange
  (jede Minute ein neuer Versuch, bis zu 24 Stunden); höchstens 30 Nachrichten
  pro Stunde gehen raus.
- Tokens und die Webhook-Adresse liegen in der Datenbankdatei, gehen nie an die
  Seite zurück und stehen nie im Log. Ein Backup von `/data` enthält sie.
- Wie schnell ein neues Issue auffällt, hängt davon ab, wie oft die offenen
  Issues abgerufen werden; das stellst du unter *Verwaltung* ein.

## Hinter einem Reverse Proxy

`docs/traefik.yaml.example` zeigt eine Route mit zwei Schlössern: auf das
eigene Netz beschränkt, und die Anmeldung des Dashboards obendrauf.
`compose.override.yaml.example` hängt den Container ins Proxy-Netz, ohne einen
Port zu veröffentlichen.

## Wie es arbeitet

Ein Container, eine SQLite-Datei, keine fremden Dienste.

- **Stündlich** — die günstigen Zähler: Sterne, Forks, Beobachter,
  Release-Downloads.
- **Täglich** — alles andere: Verkehr, Herkunft, meistbesuchte Seiten, Issues,
  CI-Läufe, Mitwirkende, Commits, Home-Assistant-Installationen.

Die Diagramme sind serverseitig erzeugtes SVG. Keine Chart-Bibliothek, kein
Build-Schritt, kein CDN — die Seiten rendern von selbst und funktionieren auch
offline.

Nach außen gehen nur Anfragen an die GitHub-API und an die
Home-Assistant-Statistik.

## Fragen

**Warum sind meine Clone-Zahlen so hoch?**
Weil die meisten davon Maschinen sind. Jeder `actions/checkout` in einem
Workflow ist für GitHub ein Clone — bei einem Matrix-Build einer pro Job. Dazu
kommen Bots und Spiegeldienste. Deshalb steht in der Kachel die Zahl der
unterschiedlichen Klonenden vorn und die Rohzahl klein darunter.

**Warum zeigt eine Integration Installationen, die ich nicht kenne?**
Home Assistant meldet pro Integrations-Domain, und die gehört allen, die diese
Integration ausliefern. Repo Stats teilt die Zahl nach Version auf und zählt
nur die Versionen aus dem eigenen Repository.

**Was passiert, wenn eine Integration ihre Domain wechselt?**
Die Domain wird bei jedem vollen Lauf gelesen, frühere werden gemerkt. Von
einer früheren Domain zählen nur die eigenen Versionen. Home Assistant
Analytics führt eine neue Domain erst, wenn sie in der Brands- oder
HACS-Default-Liste bekannt ist.

**Geht es ohne Token?**
Teilweise. Sterne, Forks und Downloads sind öffentlich. Verkehr und Clones
nicht — dafür braucht es ein Token, und genau deshalb läuft das serverseitig.

**Kann es fremde Repositories beobachten?**
Nur für die öffentlichen Zahlen. Den Verkehr sieht ausschließlich der
Eigentümer.

**Funkt es nach Hause?**
Nein. Keine Telemetrie, keine Statistik, keine Update-Prüfung.

## Mitmachen

Issues und Pull Requests sind willkommen — besonders für Zahlen, die noch
fehlen.

Wenn dir das fünfzig Insights-Seiten erspart, hilft ein ⭐ anderen, es zu
finden.

<a href="https://buymeacoffee.com/sphings"><img src="https://img.shields.io/badge/Buy%20me%20a%20coffee-FFC107?logo=buymeacoffee&logoColor=black" alt="Buy me a coffee"></a>

## Lizenz

**AGPL-3.0** — siehe [LICENSE](LICENSE).

Nutzen, ändern, betreiben: alles erlaubt. Die eine Bedingung: Wer es anderen
über ein Netzwerk anbietet, muss auch den Quellcode seiner Fassung
herausgeben. Genau darin unterscheidet sich die AGPL von der GPL — und bei
etwas, das als Dienst läuft, ist das der Fall, auf den es ankommt.

---

<sub>GitHub Statistik Dashboard · Repository-Analyse · Verkehrshistorie ·
Clone-Zähler · Sternverlauf · Release-Downloads · selbst gehostet · Docker ·
FastAPI · SQLite · Home Assistant Analytics</sub>
