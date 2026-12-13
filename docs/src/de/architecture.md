# Architektur

Hivegent besteht aus einem Browser-Frontend und einem Backend-Dienst, ergänzt durch eine Datenbank und einen Identitätsanbieter.
Das Frontend bleibt schlank, das Backend übernimmt Anmeldung, Abruf, Werkzeuge und das Sprachmodell.

```mermaid
flowchart TD
    user[Benutzer]
    browser["Frontend-SPA<br/>(TypeScript, React)"]
    oidc["Identitätsanbieter<br/>(OIDC, z. B. Rauthy)"]
    backend["Backend<br/>(Python, FastAPI)"]
    agent["Agenten-Laufzeit<br/>(Pydantic AI + Werkzeuge)"]
    db[("PostgreSQL + pgvector")]
    llm["Sprachmodell<br/>(OpenAI-kompatibel)"]
    search["Websuche<br/>(SearXNG oder OpenSERP, optional)"]
    egress["Ausgehender Proxy<br/>(Smokescreen)"]
    external["Öffentliche<br/>Web-Ziele"]
    engines["Öffentliche Suchmaschinen"]

    user --> browser
    browser <-->|Anmeldung| oidc
    browser <-->|REST + SSE| backend
    backend -.->|Token prüfen| oidc
    backend --> agent
    agent --> llm
    agent --> egress
    agent --> search
    search --> egress
    egress --> engines
    egress --> external
    backend --> db
```

## Komponenten

- Frontend: eine React-Single-Page-App für Anmeldung, Chat, Dokumente und gestreamte Antworten.
- Backend: ein FastAPI-Dienst, der jede Anfrage authentifiziert, den Agenten ausführt und den Abruf übernimmt.
- Agenten-Laufzeit: Pydantic AI, das dem Modell Werkzeuge für Suche, Lesen, Web-Abfrage, Gedächtnis und Unteragenten gibt.
- PostgreSQL mit pgvector: der einzige Datenspeicher für Dokumentenindex, Vektoren, Unterhaltungen und Gedächtnis.
  Die Dokumentdateien liegen auf der Festplatte.
- Identitätsanbieter: ein beliebiger OIDC-Dienst wie Rauthy, Keycloak oder Authentik.
  Gruppen- und Administratorrechte stammen aus den Token-Claims.
- Sprachmodell: ein beliebiger OpenAI-kompatibler Endpunkt, gehostet oder lokal, aus dem Modellkatalog des Betreibers.
- Ausgehender Proxy: Smokescreen führt jede vom Modell gewählte Verbindung und lehnt private und reservierte Adressen ab.
  Endpunkte des Betreibers nutzen unter NixOS direkte Verbindungen und in Compose private Dienstnetze oder einen eigenen Proxy für benannte externe Hosts.
- Websuche: eine optionale SearXNG- oder OpenSERP-Instanz, die wie die Datenbank neben Hivegent läuft und für den Agenten öffentliche Suchmaschinen abfragt.

## Schnittstellen

- REST für Dokumente, Unterhaltungen und Einstellungen.
- Chats werden über das Vercel AI Data Stream Protokoll gestreamt, der Fortschritt von Aufgaben über Server-Sent Events.
- MCP: ein optionaler Endpunkt unter `/mcp` erlaubt Editoren und anderen Agenten, mit derselben Anmeldung Dokumente zu suchen, zu lesen und zu ändern.
- Externe MCP-Server: der Betreiber kann entfernte MCP-Server anbinden, deren Tools der Assistent dann nutzen darf, jede Aktion nur nach Zustimmung.
- Externe Quellen: der Betreiber kann Dateiablagen wie einen Nextcloud-Ordner spiegeln, die ihre Mitglieder dann unter `/mnt/<id>` durchsuchen und lesen, im Hintergrund aktuell gehalten und schreibgeschützt, da der Spiegel eine Kopie ist.

## Bereitstellung

Compose betreibt Backend, Modelldownload, Caddy mit dem Frontend und jeden ausgehenden Proxy in eigenen Containern.
Das Beispiel ergänzt PostgreSQL, Rauthy und SearXNG.
NixOS verwendet abgeschottete systemd-Units mit eigenen IP-Regeln pro Dienst.
Siehe [Einrichtung](setup.md).
