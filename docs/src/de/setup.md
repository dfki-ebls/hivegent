# Einrichtung

Hivegent wird als die Container-Images `ghcr.io/dfki-ebls/hivegent/backend`, `ghcr.io/dfki-ebls/hivegent/web` (Caddy mit der App und diesem Handbuch) und `ghcr.io/dfki-ebls/hivegent/bridge` (die optionale Chat-Bridge) veröffentlicht, dazu kommt das Upstream-Image `ghcr.io/stripe/smokescreen` für die Egress-Proxys.
Die Hivegent-Images haben keine Shell, laufen ohne besondere Rechte und tragen als Tags die Version, `latest` und den Git-Commit.
Eine typische Bereitstellung betreibt diese Dienste mit Docker Compose, dazu PostgreSQL und einen OIDC-Identitätsanbieter.
Der Flake des Repositorys baut `compose.yaml`, ein sofort lauffähiges Beispiel mit Rauthy.

> **Ergänzende Nutzungsbedingungen:** Hivegent wird unter der MIT-Lizenz und den [Ergänzenden Nutzungsbedingungen](terms.md) des DFKI bereitgestellt.
> Mit dem Herunterladen, Installieren oder Verwenden der Software erkennen Sie die Ergänzenden Nutzungsbedingungen an.
> Bitte lesen Sie diese vorher vollständig.

## Voraussetzungen

- Docker mit Compose oder Podman.
- Ein OpenAI-kompatibler Modell-Endpunkt, gehostet (etwa OpenAI) oder lokal (etwa vLLM, SGLang oder Ollama).

## Schnellstart

1. Bauen Sie `compose.yaml` mit `nix build github:dfki-ebls/hivegent#compose-hivegent` und kopieren Sie `result` als `compose.yaml` in ein leeres Verzeichnis.
2. Erzeugen Sie in diesem Verzeichnis die Geheimnisse des Stapels, da er keine mitbringt und Compose ohne sie nicht startet:

   ```sh
   umask 077
   mkdir secrets
   db=$(openssl rand -hex 32)
   key=$(openssl rand -hex 4)
   cat > secrets/db.env <<EOF
   POSTGRES_PASSWORD=$(openssl rand -hex 32)
   HIVEGENT_DB_PASSWORD=$db
   EOF
   cat > secrets/auth.env <<EOF
   ENC_KEYS=$key/$(openssl rand -base64 32)
   ENC_KEY_ACTIVE=$key
   HQL_SECRET_RAFT=$(openssl rand -hex 32)
   HQL_SECRET_API=$(openssl rand -hex 32)
   EOF
   echo "SEARXNG_SECRET=$(openssl rand -hex 32)" > secrets/search.env
   printf 'postgresql+psycopg://hivegent:%s@db:5432/hivegent' "$db" > secrets/hivegent.DB__URL
   chmod 0400 secrets/hivegent.DB__URL
   sudo chown 65534:65534 secrets/hivegent.DB__URL
   ```

   `secrets/db.env`, `auth.env` und `search.env` enthalten die Passwörter und Schlüssel von PostgreSQL, Rauthy und SearXNG, die Compose nur deren Containern übergibt, und `secrets/hivegent.DB__URL` die Datenbank-URL mit dem Passwort der Rolle `hivegent`.
   Nur das Backend braucht diese Datei, daher gehört sie seiner UID 65534 und hat den Modus `0400`.
   Rootless Podman bildet diese UID in einen eigenen Bereich ab, ändern Sie den Besitzer dort daher mit `podman unshare chown 65534:65534 secrets/hivegent.DB__URL`.
   Rootless Docker bildet sie ebenso ab, ändern Sie den Besitzer dort daher aus einem Container heraus, etwa mit `docker run --rm -v "$PWD/secrets:/secrets" busybox chown 65534:65534 /secrets/hivegent.DB__URL`.

3. Lesen Sie die [Ergänzenden Nutzungsbedingungen](terms.md) und erkennen Sie diese an, indem Sie am Anfang der in `compose.yaml` eingebetteten `config.toml` den Wert `accept_terms = true` setzen.
   Wenn Sie Compose mit Nix erzeugen, setzen Sie `settings.accept_terms` auf `true`.
4. Setzen Sie Sprachmodell und OIDC-Aussteller wie unten beschrieben.
5. Starten Sie mit `docker compose up -d`, der erste Start dauert einige Minuten.
6. Öffnen Sie <http://localhost:8080>.

## Konfiguration

Das Backend und der Modell-Fetcher lesen `/etc/config.toml`, die Compose-Config `config.toml`, und `HIVEGENT_*`-Umgebungsvariablen, die Vorrang haben.
Verschachtelte Schlüssel verwenden einen doppelten Unterstrich, aus `[llm] default` wird `HIVEGENT_LLM__DEFAULT`.
Binden Sie Geheimnisse wie API-Schlüssel als Dateien `hivegent.<NAME>` für die Variable `HIVEGENT_<NAME>` unter `/run/secrets` ein, etwa `hivegent.LLM__PROVIDERS__LOCAL__API_KEY` mit Compose `secrets`.
Geben Sie nur dem jeweiligen Dienst Leserechte an seinen Secrets, UID 65534 für das Backend und 65533 für `fetch`.
Gemeinsame Plugin-Secrets müssen beide Benutzer lesen können.
Die Datenbank-URL enthält ein Passwort, sie ist daher ebenfalls ein solches Geheimnis, `hivegent.DB__URL`, und nie Teil der Konfigurationsdateien, da `config.toml` den Container `fetch` erreicht, der das Internet erreicht.

Das Beispiel betreibt `web` (die App und dieses Handbuch, Port 8080), `backend`, den einmaligen Modelldownload `fetch`, `db` (PostgreSQL), `auth` (Rauthy), `search` (SearXNG) und ihre Proxys.
Jeder Container läuft als unprivilegierter Benutzer mit schreibgeschütztem Root-Dateisystem, ohne Capabilities und ohne neue Privilegien.
Je zwei Dienste, die miteinander kommunizieren, teilen ein privates Netzwerk.
Das Backend wartet auf `fetch`, ohne ein Netzwerk mit ihm zu teilen.
Jeder Proxy hat eine eigene ausgehende Bridge `<Dienst>.internet` und filtert die Ziele.
Das Backend erreicht `auth` und `search` direkt und nutzt `operator` nur für den Inferenzserver auf dem Docker-Host.
`egress` vermittelt Webzugriffe und Suchanfragen, `platform` Modelldownloads und der optionale `chat-proxy` externe Chat-Anfragen.
Um Ports zu veröffentlichen, gibt Docker auch `web` und `auth` über `ingress` eine Verbindung nach außen.
Ein Dienst, der von nichts abhängt und keine Bridge hat, erhält gar kein Netzwerk.
Dienstnamen werden mit Bindestrichen verbunden und dürfen Bindestriche und Punkte enthalten, daher schlägt die Auswertung fehl, wenn zwei verschiedene Netzwerke denselben Namen erhielten, etwa das Paar `foo` und `x.internet` mit der Bridge von `foo-x`, und abgeholfen wird durch Umbenennen eines Dienstes.
Jedes Abhängigkeitspaar und jede Bridge ist ein Docker-Netzwerk, und Docker vergibt sie aus seinen Standard-Adresspools, die etwa 30 Netzwerke fassen, ein Stapel mit vielen Diensten oder Abhängigkeiten braucht daher größere `default-address-pools` in der Daemon-Konfiguration.
Für SQL-Integrationen empfiehlt sich ein privates Netzwerk zur Datenbank.
Erst `network.operator.directDatabases = true` fügt `backend.internet` hinzu und gibt dem Backend uneingeschränkten Zugriff nach außen, auch auf private Netzwerke.
Verwenden Sie diese Option nur mit unabhängigen Netzwerkregeln, die das Backend auf die benötigten Ziele beschränken.
Die Daten liegen in `hivegent-data` unter `/var/lib/hivegent`.
Das Backend bindet `hivegent-models` unter `/var/lib/hivegent-models` schreibgeschützt ein und schreibt in seinen eigenen `hivegent-cache` unter `/var/cache/hivegent`.
Nur `fetch` schreibt in das Modell-Volume und nutzt `hivegent-fetch-cache` unter `/var/cache/hivegent-fetch`.
Die Images bringen nur ihr Programm mit, daher führt `compose.yaml` aus, wie jeder Dienst läuft, etwa seinen Befehl, seine Umgebung, seinen Healthcheck und das Caddyfile von `web`.
Bearbeiten Sie Ihre Kopie von `compose.yaml` oder erzeugen Sie Ihre eigene Datei aus Nix, indem Sie `deploy.stacks` in `nix/default.nix` ein eigenes Modul hinzufügen, auf Basis der Stack-Module von `deploy.base`.

```toml
[llm]
default = "chat"
aux = "klein"

[llm.providers.local]
base_url = "http://ihr-llm-host:8000/v1"
inference_provider = "vllm"

[llm.models.chat]
provider = "local"
model = "ihr-chat-modell"
label = "Chat"
reasoning = ["low", "medium", "high"]
vision = true

[llm.models.klein]
provider = "local"
model = "ihr-kleines-vision-modell"
vision = true
chat = false

[auth]
issuer = "http://auth.localhost:8081/auth/v1/"
audience = ["hivegent-spa", "hivegent-bot"]
service_client_id = "hivegent-bot"
```

- `llm.providers.<id>`: ein Endpunkt, seine erforderliche `base_url` und sein erforderlicher `inference_provider`, also `llama.cpp`, `vllm`, `sglang`, `ollama`, `openai` für OpenAIs eigene API, `openai-compatible` für jeden anderen Server oder `system-one` für einen Server von Entscheidungsmodellen über die System-One-API, etwa vLLM mit D3.
  Passend zum Server gesetzt, aktiviert er die Steuerung des Reasonings und Korrekturen für Chat-Templates und verhindert, dass ein lokales Modell wie ein OpenAI-Modell bepreist oder tokenisiert wird.
  llama.cpp und vLLM begrenzen das Reasoning auf `llm.thinking_budget_tokens`, SGLang und Ollama schalten es nur ein und aus.
  Sein API-Schlüssel, falls er einen braucht, ist das Geheimnis `hivegent.LLM__PROVIDERS__<ID>__API_KEY`.
- `llm.models.<id>`: ein Modell, das sein `provider` als `model` bereitstellt, angezeigt als `label`.
  `reasoning` listet die Denkstufen, die das Modell umsetzt und unter denen Nutzer wählen, lassen Sie es daher für ein Modell, das jede Stufe annimmt, ungesetzt, listen Sie die Stufen eines Modells, das nur einige umsetzt, und setzen Sie `[]` für eines, das nicht denkt, was die Auswahl verbirgt und das Denken abschaltet, `vision` erlaubt Bildanhänge, und `max_tokens` und `context_window` geben seine Grenzen an.
  Ein Lauf komprimiert seinen Verlauf vor Erreichen von `context_window` und lässt dabei Platz für das Denkbudget plus `llm.reserve_tokens`, setzen Sie es daher für Server wie vLLM, die eine Antwort am Kontextfenster abschneiden, statt sie abzulehnen.
  `max_images` gibt an, wie viele Bilder sein Server höchstens in einer Anfrage annimmt, etwa vLLMs `--limit-mm-per-prompt`, und ist standardmäßig `multimodal.max_images`, das ohne Wert unbegrenzt ist.
  Darüber hinaus lässt eine Anfrage ältere Bilder des Gesprächs weg, und eine Nachricht kann nicht mehr anhängen.
  `reasoning_overrides` sendet für eine gewählte Denkstufe eine andere, etwa `{ high = "xhigh" }` für Qwen3.8, das `xhigh` anstelle von `high` umsetzt.
  `chat = false` hält ein Modell aus dem Chat heraus, etwa eines nur für eine der folgenden Rollen.
  Bei einem Anbieter `llama.cpp`, `sglang` oder `openai-compatible` nennt `family` die Modellfamilie für ihre Eigenheiten bei Werkzeugen und Schemas: `llama`, `gemma`, `qwen`, `deepseek`, `mistral`, `cohere`, `gpt-oss` oder `glm`.
  Ohne sie wählt ein bereitgestellter Name wie `Qwen/Qwen3-32B` die Familie seines Herstellers, während vLLM und Ollama die Familie selbst am Namen erkennen und `family` ablehnen.
- `llm.default`: das Chat-Modell, mit dem eine Unterhaltung beginnt, das ein großes Kontextfenster und Werkzeugaufrufe braucht.
  Gibt es mehrere Chat-Modelle, wählen Nutzer zwischen ihnen.
- `llm.aux`: ein kleines, schnelles, vision-fähiges Modell für Umwandlung, Bildbeschreibungen und Titel, immer ohne Denken.
  Ist es gesetzt, betitelt es auch neue Unterhaltungen und beschreibt die aus Dokumenten extrahierten Bilder automatisch, was sonst nur auf Anfrage geschieht.
  Alles, was dem Nutzer antwortet, darunter Unteragenten, Kompaktierung, Fallbasen und das `complete` der Sandbox, läuft auf dem Chat-Modell mit dem gewählten Denkaufwand.
  Standard ist `llm.default`.
- `llm.stt`: ein Transkriptionsmodell wie `whisper-1` für Browser ohne lokale Spracherkennung, aus, solange es nicht gesetzt ist.
- `llm.decision`: das Modell, das Ja/Nein-Fragen mit einer Wahrscheinlichkeit beantwortet, aus, solange es nicht gesetzt ist.
  Ist es gesetzt, steht der Chunker `markdown-coref` bereit, der Chunks mit dem vorherigen verbindet, wenn sie sich auf ihn beziehen.
  Jedes Modell des Katalogs kann urteilen, ein schnelles Chat-Modell ebenso wie ein Entscheidungsmodell eines `system-one`-Anbieters, das schneller und mit kalibrierten Wahrscheinlichkeiten antwortet, aber keine andere Rolle übernimmt und daher `chat = false` braucht.
- `subagents.max_cost`: höchstens so viele US-Dollar darf ein Chat-Zug samt seiner Unteragenten ausgeben, auch jener, die nach ihm noch laufen, unbegrenzt, solange es nicht gesetzt ist.
  Es zählt nur Modelle, die pydantic-ai bepreisen kann, daher begrenzen ein selbst betriebenes allein `llm.request_limit` und die Token-Grenzen.
  Ein Chat-Zug, der eine der beiden Grenzen erreicht, endet mit einer Antwort aus dem, was er hat, nicht mit einem Fehler.
- `subagents.max_steps`: so viele Modellanfragen stellt ein Unteragent, bevor er aufgefordert wird, seine Ergebnisse zu berichten, standardmäßig 30.
- `embedding.endpoint`, `rerank.endpoint` und `transparency.endpoint`: der Anbieter, über den ein entfernter Embedder (`embedding.provider = "openai"`), Reranker (`rerank.provider = "http"`, dessen Route `/rerank`) oder Wasserzeichendetektor (unter `transparency.detector_path`) läuft, mit dessen Schlüssel.
  Ein Pfad wird wie ein Link gegen die `base_url` des Anbieters aufgelöst, relativ darunter, wie `rerank`, und absolut auf deren Origin, wie `/llmhop/proxy/watermark/detect` von llmhop.
  Ein entfernter Embedder braucht außerdem `model` und dessen Ausgabegröße `dimension`.
  Ein entfernter Reranker braucht außerdem `model`, und `rerank.instruction` gibt einem anweisungsfähigen Reranker wie Qwen3-Reranker seine Aufgabe, lokal wie entfernt.
  `embedding.query_prefix` und `embedding.document_prefix` stellen voran, was das Modell erwartet, etwa `"query: "` und `"passage: "` für e5-Modelle, oder eine Anweisung wie `"Instruct: Given a question, retrieve passages that answer it\nQuery:"` vor den Anfragen von Qwen3-Embedding-Modellen.
  Ein entferntes Modell braucht sie, da ein OpenAI-kompatibler Server keine eigenen Prompts anwendet, während ein lokales Modell die mitgelieferten Prompts anwendet, wo sie leer sind.
  `embedding.request` geht an jede Anfrage, etwa `extra_body = { truncate_prompt_tokens = -1 }`, womit vLLM zu lange Texte selbst kürzt.
  Eine Änderung bettet beim nächsten Start jeden Chunk neu ein, außer es ändern sich nur die `extra_headers`.
  Nur OpenAIs eigene Modelle werden clientseitig auf ihre 8192 Tokens gekürzt, da nur ihr Tokenizer bekannt ist, daher muss jeder andere Server zu lange Texte selbst kürzen oder lehnt sie ab.
- `conversion.ocr.model`: ein Vision-Language-OCR-Modell wie LightOnOCR, das die Bilder und die PDF-Seiten, die OCR brauchen, einzeln anstelle von Tesseract liest, das dann nur noch die übrigen Formate liest, die Docling als Seiten rendert.
  Der Anbieter erhält nur diese Seiten als Bilder, aber jede Seite eines PDFs, das pdf-inspector als gescannt einstuft oder nicht einstufen kann, und jede Seite, solange `conversion.ocr.skip_native_text` aus ist.
  Er wird wie jeder Anbieter erreicht, über seinen Unix-Socket aus `network.unix_sockets`, falls zugeordnet, und ohne Weiterleitungen zu folgen.
  Eine Seite, die er nicht liest, etwa weil er sich wiederholt, liest Tesseract in den `conversion.ocr.languages`, während ohne Sprache die Konvertierung scheitert, die die vorige Fassung des Dokuments behält, und die Synchronisierung einer Quelle versucht sie erneut.
  `endpoint` nennt seinen Anbieter, mit dessen Schlüssel, `preset` Doclings Preset dafür, etwa `lightonocr3_4b`, und `model` den Namen, unter dem der Anbieter es bereitstellt, falls er von dem des Presets abweicht, während `concurrency` die gleichzeitig laufenden Seiten eines Dokuments begrenzt (standardmäßig 4).
  Bereits konvertierte Dokumente bleiben, wie sie sind.
- `conversion.extract_macros`: ob eine Konvertierung die Makros und Skripte anhängt, die ein Dokument enthält, etwa das VBA einer Office-Datei, Python in Excel oder die Basic- und Python-Makros einer OpenDocument-Datei, als Codeblöcke unter einer Überschrift `Macros`, gelesen, ohne sie auszuführen (standardmäßig an).
  Bereits konvertierte Dokumente bleiben, wie sie sind.
- `db.url`: die PostgreSQL-Verbindungszeichenfolge, die ihr Passwort enthält, geben Sie sie daher als Geheimnis `hivegent.DB__URL` an, es sei denn, sie hat keines, wie etwa eine über den Unix-Socket eines lokalen PostgreSQL.
  Verwenden Sie PostgreSQL 17 oder neuer mit aktiviertem pgvector.
  Die mitgelieferte Datenbank erfüllt diese Anforderungen.
- `db.pool_size`, `db.max_overflow` und `db.pool_timeout_seconds`: die Verbindungen, die ein Server offen hält (Standard 10), die, die er unter Last zusätzlich öffnet (Standard 10), und wie lange eine Anfrage auf eine wartet, bevor sie scheitert (Standard 30 Sekunden).
  Die Sperren des Servers halten eigene Verbindungen außerhalb des Pools, bemessen Sie `max_connections` von PostgreSQL daher für `pool_size + max_overflow` plus etwa 2 je Server.
- `auth.issuer`: die Aussteller-URL des OIDC-Anbieters, ohne die `hivegent serve` nicht startet, über `https` bereitgestellt, außer ihr Host ist `localhost`, eine Subdomain davon, `127.0.0.1` oder `::1`.
  Sie muss den Aussteller im Discovery-Dokument des Anbieters nennen, bis auf einen abschließenden Schrägstrich, dessen genaue Schreibweise dann das `iss` der Tokens tragen muss.
  Nur `hivegent dev`, der lokale Entwicklungsserver, läuft ohne sie, lauscht auf der Loopback-Adresse und handelt bei jeder Anfrage als Entwicklungsnutzer.
  Er beantwortet nur Anfragen, die einen Loopback-Host nennen und von einem Loopback-Ursprung oder keinem kommen, sodass weder eine andere Website noch ein auf Loopback umgebundener Name ihn erreicht.
  Ein unter einem öffentlichen Namen weitergeleiteter Port, etwa bei GitHub Codespaces im Browser (`*.app.github.dev`), wird daher mit 403 abgewiesen, leiten Sie die Ports 5173 und 8000 des Devcontainers stattdessen auf Loopback weiter, wie es VS Code auf dem Desktop oder `gh codespace ports forward 5173:5173 8000:8000` tut.
- `auth.audience`: die akzeptierten Token-Zielgruppen, die genauen IDs der Clients, die die API aufrufen dürfen, etwa der SPA und des Bridge-Bots.
- `auth.service_client_id`: der Client der Teams-Bridge, dessen Tokens nur den globalen Arbeitsbereich lesen, nur im Lesemodus, ohne Erinnerungs- und Unterhaltungs-Tools, und nur die Chat-Route erreichen.
  Die Bridge erklärt diese Prinzipalart bei jeder Anfrage, sodass das Backend ihr Token andernfalls ablehnt, und antwortet nur den Teams-Mandanten, die ihr `teams.allowedTenants` nennt (`bridge/README.md`).

Häufige Ergänzungen sind `HIVEGENT_TOOLS__SEARCH_URL` für die Websuche, `HIVEGENT_EMBEDDING__MODEL` für das Embedding-Modell und `HIVEGENT_MCP__BASE_URL`, die öffentliche URL des Endpunkts, deren Pfad genau `/mcp` sein muss, etwa `https://hivegent.example.com/mcp`, für den MCP-Endpunkt, der das Secret `hivegent.MCP__CONFIRMATION_KEY` braucht, eine Zufallszeichenkette wie `openssl rand -hex 32`, die die Bestätigungen seiner Clients signiert.
`HIVEGENT_DOCS_URL` nennt, wo dieses Handbuch bereitgestellt wird, etwa `/docs/`, und zeigt in der App einen Link darauf, das NixOS-Modul und der Stapel setzen es dorthin, wo sie das Handbuch bereitstellen, sofern sie eines mitliefern.
In Compose lenkt `HIVEGENT_DOCS_URL: https://docs.example.com/` im `environment` von `backend` den Link auf ein anderswo bereitgestelltes Handbuch.

`tools.disabled` hält Werkzeuge vom Modell fern, benannt etwa wie `web_search`, und ist der einzige Weg dazu, da weder Benutzer:innen noch Anfragen es können.
Voreingestellt ist die leere Liste, und ein zurückgehaltenes Werkzeug bleibt auch den Unteragenten verwehrt, sodass die Gesprächswerkzeuge zu nennen auch den Unteragenten `conversations` abschaltet.
Ein unbekannter Name verhindert den Serverstart mit einem Fehler, der die gültigen Namen aufzählt.

`HIVEGENT_RAGOLD__URL` gibt an, wo eine RAGold-Instanz läuft, wodurch Nutzer eine Antwort mit ihren Dokumenten als Goldstandard-Eintrag übertragen können.
`HIVEGENT_RAGOLD__PROJECT` benennt das RAGold-Projekt, dem diese Einträge zugeordnet werden (Standard `Hivegent`).
Die URL muss genau der Origin sein, unter dem RAGold antwortet, und vom Browser der Nutzer:innen ohne Weiterleitungen erreichbar sein, da die Übertragung nur Nachrichten von diesem Origin annimmt.
Ein Eintrag enthält höchstens `HIVEGENT_RAGOLD__MAX_DOCUMENTS` Dokumente (Standard 100), jedes mit höchstens `HIVEGENT_RAGOLD__MAX_FILE_BYTES` (Standard 50 MiB, die Grenze von RAGold) und zusammen mit höchstens `HIVEGENT_RAGOLD__MAX_BYTES` (Standard 500 MB), größere werden abgelehnt.

Skills sind Ordner mit Anweisungen und Skripten im Format [Agent Skills](https://agentskills.io), die der Assistent für passende Aufgaben lädt.
`skills.dir` nennt ein Verzeichnis globaler Skills, je ein Ordner mit einer `SKILL.md`, die alle Benutzer:innen unter `/skills/srv` sehen und niemand über Hivegent ändert, es darf also im Nix-Store liegen.
Benutzer:innen installieren oder schreiben ihre eigenen Skills und die ihrer Gruppen in den Einstellungen, als ZIP-Archive oder eine `SKILL.md`, abgelegt in `<data_dir>/skills/`, je höchstens `skills.max_files` Dateien (Standard 512) mit `skills.max_bytes` (Standard 16 MiB).
Skill-Skripte laufen in der Python-Sandbox, daher laufen nur dafür geschriebene Skripte mit einer Funktion `main`, die übrigen bleiben lesbar.
Ein Skill ist kein Dokument, die Dokument-Tools erreichen ihn daher nie, der Assistent liest seine Dateien nur, indem er den Skill lädt, und er schreibt nie einen, nur Menschen ändern Skills.

Ein Skill einer Gruppe läuft mit den Rechten derer, die ihn nutzen, nie mit denen seiner Autor:innen.
Er erreicht also nichts, was seine Nutzer:innen nicht auch allein erreichen, doch wer die Bibliothek einer Gruppe schreibt, lenkt, was die Läufe ihrer Leser:innen innerhalb deren Rechte tun, etwa welche Dokumente sie lesen oder welche Änderungen sie vorschlagen.
Gewähren Sie Schreibzugriff auf eine Gruppe nur Personen, denen ihre Leser:innen das zutrauen, und prüfen Sie Änderungen an ihren Skills wie Code.

`llm.instructions` enthält Ihre eigenen Anweisungen für jeden Chat, etwa Hausregeln oder einen Ton, und wird dem System-Prompt mit der Autorität Ihrer Konfiguration hinzugefügt, für alle Benutzer:innen gleich.
Voreingestellt ist leer.
Benutzer:innen tragen ihre eigenen unter Einstellungen, Anweisungen ein, die den Assistenten als eigene Worte der Benutzer:in erreichen und seine Regeln nicht außer Kraft setzen können.

[Plugins](plugins.md) ergänzen Tools, Konverter, Chunker und Skills, aktiviert per Name in `plugins.enabled`.
Der Nix-Build installiert sie aus ihren Projektverzeichnissen in die virtuelle Umgebung des Backends, daher nehmen das Backend-Image und das NixOS-Modul sie beim Bauen auf, nicht zur Laufzeit.

`mcp_servers.<id>` verbindet den Assistenten mit einem entfernten MCP-Server, dessen Tools er als `<id>_<tool>` angeboten bekommt.
Die ID besteht aus Kleinbuchstaben, Ziffern und Bindestrichen und darf den Namen eines eingebauten Tools wie `read`, `web` oder `delegate` nicht einleiten, die Delegationstools der Unteragenten eingeschlossen, auch solange diese aus sind, sonst startet der Server nicht.
Einträge folgen der Notation von MCP-Client-Konfigurationen wie `.mcp.json` und Claude Desktop: `type` ist `"http"` (oder `"streamable-http"`) für einen Streamable-HTTP-Endpunkt und `"stdio"` für einen Server, den das Backend als Unterprozess startet, und ohne `type` bedeutet ein `command` stdio und eine `url` HTTP.
Jede Art nimmt nur die Felder ihrer eigenen Art, und `sse` wird abgelehnt.
Die Standardfelder `command`, `args`, `env`, `cwd`, `url` und `headers` behalten Namen und Bedeutung, alles andere hier ist eine Ergänzung.

```toml
[mcp_servers.crm]
url = "https://crm.example.com/mcp"
groups = ["sales"]
allowed_tools = ["find_contact", "add_note"]
effects = { find_contact = "read" }

[mcp_servers.crm.oauth]
client_id = "hivegent"
issuer = "https://id.example.com"
scopes = ["crm"]
```

- `url`, nur bei HTTP: der Streamable-HTTP-Endpunkt.
- `headers.<name>`: ein fester Header mit einem Klartextwert.
- `secret_headers.<name>`: ein fester Header wie ein API-Schlüssel, übergeben als Secret `hivegent.MCP_SERVERS__<ID>__SECRET_HEADERS__<NAME>`.
- `oauth`: OAuth-Client-Credentials, deren `client_secret` das Secret `hivegent.MCP_SERVERS__<ID>__OAUTH__CLIENT_SECRET` ist und nur an den Autorisierungsserver geht, den `issuer` nennt.
- `groups`: die Gruppen, deren Mitglieder den Server sehen, bei leerer Liste alle und auch die Teams-Bridge.
- `allowed_tools`, Pflicht: die angebotenen Tools, benannt wie auf dem Server, sodass ein Tool, das der Server später ergänzt, zurückgehalten wird, bis Sie es nennen, oder `"*"` für alle, was nur ein `trusted` Server haben darf.
- `effects`: was Tools dürfen, benannt wie auf dem Server, `read`, `write` oder `execute`, was ihre Hinweise übersteuert.
- `trusted`: ob die Tool-Hinweise des Servers zählen (Standard `false`).
  Ein als nur lesend markiertes Tool liest, eines, das weder als destruktiv noch als offen markiert ist, schreibt, und jedes andere führt aus.
  Jedes andere Tool eines nicht vertrauenswürdigen Servers führt aus.
  Die Anweisungen eines vertrauenswürdigen Servers erreichen auch den Assistenten, mit der Autorität Ihrer eigenen Konfiguration.
- `timeout_seconds`: die Grenze für den Verbindungsaufbau und jede Anfrage (Standard 30).
- `refresh_seconds`: wie oft der Server erneut nach seinen Tools gefragt wird, um eine Änderung zu übernehmen, die er nicht ankündigt (Standard 300).
- `forward_user`, nur bei HTTP: ob jeder Tool-Aufruf dem Server seine Aufrufer:in im Header `X-Hivegent-User` nennt (Standard `false`), eine Person mit dem Claim `sub` ihres Tokens und die Teams-Bridge mit `auth.service_client_id`.
  Sonst wird nichts über die Person gesendet, weder Name noch E-Mail noch Gruppen, und das Abfragen der Tools nennt niemanden.
  Jeder solche Aufruf öffnet eine eigene Verbindung, da der Header zur Aufrufer:in gehört.

Der Claim `sub` ist pseudonym, aber nach der DSGVO dennoch ein personenbezogenes Datum, da der Identitätsanbieter ihn einer Person zuordnet.
Aktivieren Sie `forward_user` nur für einen Server, der Aufrufe zuordnen muss, etwa für seine eigene Zugriffskontrolle oder sein Audit-Log, halten Sie die Übermittlung mit Zweck und Rechtsgrundlage in Ihrem Verzeichnis von Verarbeitungstätigkeiten fest, und schließen Sie einen Auftragsverarbeitungsvertrag, wo eine andere Stelle den Server betreibt.

Ein stdio-Server, etwa ein Community-Paket, wird mit `command` und `args` gestartet, der Befehl muss also im `PATH` des Backends liegen, und `cwd` setzt sein Arbeitsverzeichnis.

```toml
[mcp_servers.git]
command = "uvx"
args = ["mcp-server-git", "--repository", "/mnt/handbook"]
groups = ["sales"]
allowed_tools = ["git_log", "git_show"]

[mcp_servers.git.env]
LOG_LEVEL = "warning"
```

Das ist die TOML-Form des `mcpServers`-Eintrags `{"git": {"command": "uvx", "args": ["mcp-server-git", "--repository", "/mnt/handbook"], "env": {"LOG_LEVEL": "warning"}}}` samt `groups`.

- `env.<name>`: eine Umgebungsvariable mit einem Klartextwert.
- `secret_env.<name>`: eine Umgebungsvariable wie ein API-Schlüssel, angegeben als Secret `hivegent.MCP_SERVERS__<ID>__SECRET_ENV__<NAME>`.

Der Prozess erhält nur diese Variablen und eine minimale Basis (`PATH`, `HOME` und einige weitere), nie die Umgebung des Backends, die dessen Secrets enthält.
Er wird mit dem Backend gestartet, nach einem Fehler wie jeder andere Server neu gestartet und beendet, wenn das Backend stoppt.
Er läuft mit den Rechten des Backends und außerhalb der Egress-Beschränkung von Hivegent, kann also jede Adresse erreichen, die der Host erlaubt, und nur ein Operator kann einen deklarieren.
Installieren Sie nur Server, denen Sie vertrauen, und setzen Sie `trusted` nur, wenn Sie auch ihren Hinweisen vertrauen.
Unter NixOS ergänzt `services.hivegent.mcpPackages` den `PATH` des Dienstes um Pakete wie `[ pkgs.uv ]`.
Tragen Sie die Zieladressen des Servers in `network.operator.allowedAddresses` ein, auch für Paketdownloads mit `uvx` oder `npx`.

Ein lesendes Tool läuft in jedem Modus, jedes andere wird im Modus Lesen nicht angeboten und fragt vor jedem Aufruf nach, sodass der Teams-Bridge nur die lesenden Tools von Servern ohne `groups` bleiben.
Jeder Aufruf handelt mit den Zugangsdaten des Deployments statt denen der Person, geben Sie einem Server daher nur, was jedes Mitglied seiner `groups` tun darf.
Hivegent hält eine Verbindung pro Server (bei stdio einen Prozess) und verbindet sich mit wachsendem Abstand neu, und solange ein Server nicht erreichbar ist, werden seine Tools mit einem kurzen Hinweis an den Assistenten zurückgehalten, statt die Antwort scheitern zu lassen.
Admins sehen den Status jedes Servers und die Wirkung seiner Tools unter Administration, Integrationen.

`databases.<id>` lässt den Assistenten eine SQL-Datenbank erkunden und lesen sowie die Statements ausführen, die der Betreiber geschrieben hat, und `apis.<id>` die Operationen einer HTTP-API aufrufen, als Tools namens `<id>_<tool>` mit denselben ID-Regeln wie bei einem MCP-Server, die gemeinsam gelten, sodass keine ID zwei davon benennt.

```toml
[databases.erp]
url = "postgresql+psycopg://hivegent@db.example.com:5432/erp"
tables = ["orders", "customers"]
groups = ["sales"]
instructions = "Bestellungen der letzten fünf Jahre, Beträge in Euro."

[databases.erp.statements.close_order]
description = "Schließt eine Bestellung anhand ihrer ID."
sql = "UPDATE orders SET closed = true WHERE id = :id"
params = { id = "integer" }
effect = "write"

[apis.crm]
url = "https://crm.example.com/api/v1"
spec = "/etc/hivegent/crm-openapi.yaml"
operations = ["getContact", "addNote"]
header_parameters = ["X-Request-Id"]
headers = {}
```

- `databases.<id>.url`: eine SQLAlchemy-URL ohne Passwort, das das Secret `hivegent.DATABASES__<ID>__PASSWORD` ist, und der Treiber ihres Dialekts muss installiert sein, was beim Start geprüft wird.
  PostgreSQL, MySQL und SQLite werden unterstützt.
- `tables`: die Tabellen und Views, die der Assistent auflistet, beschreibt und über `<id>_select` liest, und keine anderen.
  Der Assistent schreibt nie SQL, eine Auswahl nennt Tabelle, Spalten, Filter, Gruppen, Aggregate und Sortierung, die gegen die Tabelle geprüft und mit gebundenen Werten übersetzt werden.
  Ein Join ist eine View, die der Betreiber anlegt und hier nennt.
- `statements.<name>`: ein Statement des Betreibers, angeboten als Tool `<id>_<name>` mit seiner `description`, dessen `sql` jeden Parameter als `:name` bindet und dessen `params` ihre Typen angeben, `string`, `integer`, `number`, `boolean`, `date` oder `datetime`.
  Ein Statement, dessen Parameter von denen abweichen, die sein `sql` bindet, verhindert den Start des Servers.
  `effect = "read"` (Standard) führt es in einer schreibgeschützten Transaktion aus, `effect = "write"` schreibt es fest und fragt vor jedem Aufruf nach.
  Eine Datenbank braucht `tables`, `statements` oder beides.
- `max_rows` und `timeout_seconds`: die Zeilen, die eine Auswahl oder ein Statement liefert (Standard 100), und ihr Statement-Timeout (Standard 20).
  Die Rechte des Datenbankkontos begrenzen weiterhin, was ein Statement berührt, geben Sie dem Konto daher nur, was Tabellen und Statements brauchen.
- `apis.<id>.url` und `spec`: die Basis-URL, an die Anfragen gehen und deren Origin die einzige ist, die sie erreichen dürfen, und der Pfad des OpenAPI-3-Dokuments, JSON oder YAML, dessen `$ref`s auf die eigenen `components` aufgelöst werden.
- `operations`: die angebotenen `operationId`s, jede als Tool `<id>_<operationId>` mit den Parametern der Operation, und eine unbekannte ID verhindert den Start des Servers.
  Header- und Cookie-Parameter werden nur angeboten, wenn `header_parameters` (ohne Beachtung der Groß- und Kleinschreibung) und `cookie_parameters` sie nennen, standardmäßig keine, da das Deployment stattdessen authentifiziert.
- `headers.<name>`: ein fester Header mit einem Klartextwert, etwa `OCS-APIRequest = "true"` für die OCS-API von Nextcloud.
- `secret_headers.<name>`: ein fester Header wie ein API-Schlüssel, übergeben als Secret `hivegent.APIS__<ID>__SECRET_HEADERS__<NAME>`.
  Ein Name ist entweder Klartext oder Secret, nicht beides.
- `max_response_bytes` und `timeout_seconds`: die Bytes einer Antwort, die gelesen werden (Standard 1 MB), und die Grenze für eine Anfrage (Standard 20).
- `groups` und `instructions`: die Gruppen, deren Mitglieder sie sehen, bei leerer Liste alle und auch die Teams-Bridge, und was der Assistent über ihre Daten erfährt oder wann er sie nutzen soll.

Eine Auswahl, ein lesendes Statement und eine Operation per `GET` oder `HEAD` lesen und laufen in jedem Modus, ein schreibendes Statement und jede andere Methode werden im Modus Lesen nicht angeboten und fragen vor jedem Aufruf nach, sodass der Teams-Bridge nur die lesenden Tools von Quellen ohne `groups` bleiben.
Wie die Tools eines MCP-Servers gehören sie weder zu einer Person noch zu den Arbeitsbereichen, sie werden also unabhängig davon angeboten, welche Dokumente ein Chat auswählt.
Jeder Aufruf handelt mit den Zugangsdaten des Deployments statt denen der Person, geben Sie einem Konto oder API-Schlüssel daher nur, was jedes Mitglied der `groups` tun darf.
Admins sehen Host, Gruppen und die Wirkung der Tools jeder Quelle unter Administration, Integrationen.

`sources.<id>` spiegelt eine externe Dateiablage, etwa einen Nextcloud-Ordner, in Hivegent, wo die Mitglieder ihrer `groups` sie unter `/mnt/<id>` finden und wie jeden Arbeitsbereich durchsuchen, zitieren und ansehen.
Nur diese Konfiguration legt Quellen an, ihre Geheimnisse in Credential-Dateien, sodass weder Nutzer noch Gruppen eine hinzufügen oder ihre Zugangsdaten erreichen.

```toml
[sources.handbook]
connector = "webdav"
url = "https://cloud.example.com/remote.php/dav/files/hivegent/Handbook/"
username = "hivegent"
groups = ["sales"]
interval_minutes = 15
```

- `connector`: wie die Quelle erreicht wird, `webdav` eingebaut für WebDAV-Server wie Nextcloud und `local` für ein eingehängtes Verzeichnis, weitere aus aktivierten [Plugins](plugins.md).
- `url`: die Wurzel der Quelle, von `webdav` benötigt, deren Host, oder einer aus `hosts`, der einzige ist, den eine Anfrage erreichen darf.
- `username` und `password`: Basic-Authentifizierung, das Passwort als Geheimnis `hivegent.SOURCES__<ID>__PASSWORD`.
  Für Nextcloud teilen Sie den Ordner mit einem eigenen Konto, legen dafür unter Einstellungen, Sicherheit ein App-Passwort an und lassen `url` auf den Ordner unter `/remote.php/dav/files/<konto>/` zeigen.
- `groups`: die Gruppen, deren Mitglieder die Quelle sehen, alle und die Teams-Bridge, wenn leer.
- `interval_minutes`: wie oft die Quelle abgeglichen wird (Standard 15).
  Eine Datei, deren Löschung die Quelle meldet, wie Nextcloud es tut, oder die in einer vollständigen Auflistung fehlt, wird beim nächsten Abgleich gelöscht, wie bei rclone, da der Spiegel ein Cache ist und eine falsche Löschung nur einen neuen Download kostet.
  Eine Auflistung, die die Quelle teilweise verweigerte, löscht nur die Dateien, deren Löschung die Quelle meldet.
- `max_sweep_share`: der Anteil des Spiegels, den ein Abgleich für Dateien löschen darf, die die Quelle verloren hat, weil sie in einer Auflistung fehlen oder nicht mehr gespiegelt werden können (Standard 0,5), darüber, und über 10 Dateien, oder bei einer leeren Auflistung warten diese Löschungen auf die Bestätigung eines Admins unter Administration, Quellen, da ein Ausfall wie ein leerer Ordner aussieht.
  Zurückgehaltene Dateien bleiben im Spiegel, bis die Quelle sie wieder auflistet oder ein Admin bestätigt, von der Quelle gemeldete Löschungen werden nie zurückgehalten, und der Rest des Abgleichs wird übernommen.
- `options`: die eigenen Einstellungen des Connectors, für `webdav` `max_depth`, die tiefste Ordnerebene unter `url`, die gelistet wird (Standard 32), da eine tiefere den Abgleich scheitern lässt, und `max_file_size_bytes`, die größte Datei, die gelesen wird (Standard 50 MiB).
- `conversion` und `chunking`: die IDs der Pipelines, mit denen ihre Dateien konvertiert und in Chunks zerlegt werden (Standard `auto`, wie bei einem Upload), beim Start geprüft.

Eine Quelle ist schreibgeschützt: weder der Assistent noch jemand anderes ändert sie oder ihren Spiegel, den nur der Abgleich schreibt.
Ein Abgleich lädt nur, was sich geändert hat, Nextcloud meldet das günstig und jeder andere WebDAV-Server wird vollständig aufgelistet, und er konvertiert und indexiert die Dateien wie Uploads nach `sources/<id>` im Datenverzeichnis.
Eine umbenannte Datei behält ihr Dokument, während versteckte Dateien und eine Datei, die ihren Namensstamm mit einer anderen teilt, etwa `report.pdf` neben `report.docx`, übersprungen werden.
Ein Ordner oder eine Datei, deren Auflistung der Server verweigert, etwa weil das Konto sie nicht lesen darf, lässt den Abgleich nicht scheitern, der wie bei rclone alles andere spiegelt, aber keine in dieser Auflistung fehlende Datei löscht und die verweigerten Pfade als Fehler der Quelle nennt, während eine Wurzel, die der Server verweigert oder nicht beantwortet, den Abgleich scheitern lässt.
Admins sehen unter Administration, Quellen den letzten Abgleich, die Anzahl der Dateien, den Fehler, den Fortschritt und die zurückgehaltenen Löschungen jeder Quelle und fordern dort einen Abgleich an, den ein Serverprozess innerhalb einer Minute startet, oder gleich nach dem noch laufenden Abgleich.
Ein Abgleich, der Löschungen zurückhält, lädt und verschiebt trotzdem alles andere, und ein Admin bestätigt die Löschungen dort, nachdem er die Quelle geprüft hat.
Eine aus der Konfiguration entfernte Quelle verliert beim nächsten Start ihren Spiegel und ihre Dokumente.
Tragen Sie die Quelle und alle zusätzlich benötigten Hosts des Konnektors unter `network.operator` ein.

Eine `local`-Quelle spiegelt ein Verzeichnis, das der Betrieb in den Server eingehängt hat, ohne eigene `url`, `hosts` oder Zugangsdaten, da das Betriebssystem den Zugriff übernimmt.
Sie listet bei jedem Abgleich alle Dateien auf, nutzen Sie für Nextcloud daher stattdessen `webdav`, das Änderungen und Umbenennungen günstig meldet.

```toml
[sources.share]
connector = "local"
options = { path = "/mnt/share" }
```

- `path`: das absolute Verzeichnis, das ein aktiver Einhängepunkt sein muss, außer bei `require_mount = false`, damit eine getrennte Freigabe den Abgleich scheitern lässt, statt wie eine leere auszusehen.
- `max_depth` und `max_file_size_bytes`: wie bei `webdav`.

Symlinks und Spezialdateien werden übersprungen und nie verfolgt, auch nicht, wenn eine Datei nach der Auflistung durch einen ersetzt wird, und ein Ordner oder eine Datei, die nicht gelesen werden kann, wird wie bei `webdav` als verweigert genannt.
Eine SMB-Freigabe wird unter NixOS mit einer Zugangsdatei mit den Zeilen `username=` und `password=` eingehängt, die nur root lesen darf:

```nix
fileSystems."/mnt/share" = {
  device = "//files.example.com/share";
  fsType = "cifs";
  options = [ "credentials=/run/secrets/share" "ro" "uid=hivegent" "x-systemd.automount" "noauto" ];
};
```

Mit Docker hängt ein benanntes Volume sie ein, und der Dienst bindet es schreibgeschützt unter demselben Pfad:

```yaml
services:
  backend:
    volumes:
      - share:/mnt/share:ro
volumes:
  share:
    driver_opts:
      type: cifs
      device: //files.example.com/share
      o: username=hivegent,password=secret,ro
```

Die Seiten der Administration zeigen die geltenden Modelle, Plugins, Integrationen, Quellen, Pipelines und globalen Skills schreibgeschützt, da sie alle aus dieser Konfiguration stammen, und enthalten den Wartungsmodus und den Abgleich der Arbeitsbereiche mit ihren Dateien.
Ihre Übersicht listet die Benutzer und Gruppen, die etwas gespeichert haben, mit ihren Dokumenten und Unterhaltungen, da die Mitgliedschaft allein beim Identitätsanbieter liegt.
Admins können nicht als andere Benutzer handeln, das Annehmen fremder Identitäten wurde bewusst entfernt, sodass ein Admin nur sieht, was sein eigenes Token gewährt.

`HIVEGENT_DEBUG__ENABLE=true` ergänzt den Tool- und Chat-Debugger für Admins, die es sonst nicht gibt.
Der Chat-Debugger öffnet nur die eigenen Unterhaltungen des Admins.

Traces werden über OTLP/HTTP an `logfire.otlp_endpoint` exportiert, etwa Grafana Tempo, und mit dem Credential `hivegent.LOGFIRE__TOKEN` an Pydantic Logfire.
Ihre Anfrage-Spans enthalten keine Argumente der API, etwa Chat-Inhalte, und ihre Modell- und Tool-Spans keine Prompts, Antworten oder Tool-Argumente und -Ergebnisse, außer mit `logfire.include_content = true`, das auch MCP-Anfragen und Sandbox-Code mit ihren Inhalten aufzeichnet, und nie Bilder oder andere Binärinhalte.

`rate_limits.<route>` begrenzt Chat-Züge, Antworten auf Freigaben und Fragen eines Zugs (`resume`), Uploads, Transkriptionen, Generierungen und Wasserzeichenprüfungen jeder Person als Token-Bucket aus `burst` Anfragen, der mit `per_minute` nachgefüllt wird.
Jeder Serverprozess hält eigene Buckets, hinter einem Load Balancer mit mehreren Servern erhält eine Person jede Grenze also einmal pro Server.
`jobs.max_owner_jobs` (Standard 20) und `jobs.max_owner_spool_bytes` (Standard 2 GiB) begrenzen die unfertigen Upload-Jobs jeder Person und die Bytes, die diese zwischengespeichert auf der Platte halten, wer eine überschreitet, erhält ein 429.
`jobs.max_concurrency` (Standard 4) begrenzt die Dokumente, die alle Jobs und Quellsynchronisierungen zusammen gleichzeitig konvertieren, am besten mindestens `compute.worker_processes`.
`rate_limits.teams` enthält dieselben Grenzen für die Teams-Bridge, deren Buckets sich alle Teams-Benutzer teilen, weshalb `request` und `chat` standardmäßig weit höher liegen, 200 Chat-Züge auf einmal und 120 pro Minute.

Das `/tmp` einer Unterhaltung wird nach `conversations.ttl_hours` ohne Aktivität gelöscht (Standard 72), einstellbar mit `HIVEGENT_CONVERSATIONS__TTL_HOURS`.
Zur Freigabe vorgemerkte Änderungen bleiben, bis sie beantwortet sind oder die Unterhaltung gelöscht wird.

### Ausgehende Verbindungen

Die Regeln stehen in `nix/hivegent/network.nix`.
Setzen Sie die folgenden Optionen unter `services.hivegent.network` auf NixOS oder `network` in Compose.
Die Nix-Module erzeugen daraus die Proxy-Einstellungen der Anwendung und die Proxy-Umgebungsvariablen von `fetch` und `bridge`.
Setzen Sie andere Umgebungsvariablen beim jeweiligen Dienst, etwa in `services.backend.environment`.

| Verkehr                  | NixOS                                                                                                     | Compose                                                                                                                        |
| ------------------------ | --------------------------------------------------------------------------------------------------------- | ------------------------------------------------------------------------------------------------------------------------------ |
| Endpunkte des Betreibers | Direkt zu `operator.allowedAddresses`                                                                     | Private Netze zu Diensten in `operator.internal`, optionaler Proxy `operator` für die genauen Hostnamen in `operator.external` |
| Web-Tools                | `web.allowHosts` und `web.denyHosts` über `egress`, ohne die IP-Adressen des Betreibers                   | Gleiche Regeln für `web_fetch` und die Suchmaschinen im Beispiel, ohne die externen Hostnamen des Betreibers                   |
| Modelldownloads          | `fetch.hosts` über `platform`                                                                             | Gleiche Regeln in einem eigenen Netz                                                                                           |
| Chat                     | `bridge.hosts` über `chat-proxy`, direkte Ausnahmen in `bridge.directHosts` und `bridge.allowedAddresses` | Gleicher Proxy, direkter Zugriff auf Dienstnamen und Aliasse aus `services.bridge.dependsOn`                                   |

Webregeln schließen Subdomains ein und Verbote haben Vorrang.
Der Download-Proxy erlaubt `huggingface.co` und `hf.co` mit ihren Subdomains sowie den exakten Tokenizer-Host `openaipublic.blob.core.windows.net`.
In `fetch.hosts` erfasst `*.example.org` nur Subdomains.
Die Proxys für Betreiber und Chat verwenden exakte Hostnamen.
Bei leerer Hostliste entfällt der jeweilige Proxy.
Tragen Sie Hosts für Discovery, Schlüssel und Tokens in die jeweilige Liste ein.
In Compose startet das Backend nicht, wenn ein Host seiner Einstellungen weder in `operator.internal` noch in `operator.external` steht.
Wenn Sie `bridge.hosts` überschreiben, geben Sie neben dem externen Identitätsanbieter auch die benötigten Teams-Hosts an.

Compose setzt `security.operator_proxy_url`, sobald `operator.external` Hosts enthält.
Nur die Dienstnamen und Aliasse aus `operator.internal` umgehen den Proxy über `security.operator_direct_hosts`.
Ohne diesen Proxy verbindet sich das Backend direkt innerhalb seiner erlaubten Netze.
`operator.privateRanges` gilt für alle externen Hosts des Betreibers.
Die Bereiche müssen in RFC 1918 oder im eindeutig lokalen IPv6-Bereich `fc00::/7` liegen, andere wie `100.64.0.0/10` lehnt der Build ab.
Beschränken Sie die Bereiche im Beispiel möglichst auf die Adresse Ihres Docker-Gateways.

Unter NixOS bereitet der eigene Benutzer `hivegent-fetch` standardmäßig vor dem ersten Start und nach Konfigurationsänderungen mit `hivegent fetch` die Modelle vor.
Dazu lädt er die Modelle der installierten Pipelines und die lokalen Embedding- und Rerank-Modelle.
Das Backend liest `/var/lib/hivegent-models` offline und schreibt seinen privaten Cache nach `/var/cache/hivegent`.
Ein noch fehlendes Modell schlägt dort fehl, wo es geladen wird, und nennt sich dabei, und `systemctl restart hivegent-fetch` lädt es herunter.
Der Dienst `fetch` macht es genauso mit dem Backend-Image und läuft bei jedem Start des Stapels vor dem Backend, und `docker compose run --rm fetch` lädt ein fehlendes Modell herunter.
Der Download-Dienst erreicht nur `hivegent-platform` auf `127.0.0.2`.
Er liest die Modelleinstellungen und erhält nur die Zugangsdaten der Plugins und `HF_TOKEN` für geschützte Hugging-Face-Modelle.
Das Backend erhält kein `HF_TOKEN`, der Download-Dienst hat keinen Zugriff auf die Daten oder die Datenbank.
Stellen Sie `hivegent-fetch.HF_TOKEN` über `services.hivegent.hfToken` oder den Credential-Speicher des Systems bereit.
Der Container `fetch` erhält dieselben Zugangsdaten und bindet nur die Modelle und seinen eigenen Cache ein.

Tragen Sie unter NixOS die benötigten IP-Adressen oder CIDR-Bereiche des Backends in `network.operator.allowedAddresses` ein, standardmäßig erreicht es nur lokale Dienste.
Das Backend erreicht außerdem `127.0.0.1` und den optionalen Web-Proxy auf `127.0.0.4`.
Der Build lehnt ungültige Einträge, alle Adressen umfassende Netze und Überschneidungen mit dem Download- oder Chat-Proxy (`127.0.0.3`) ab.
Die Regeln erfordern die unter NixOS aktivierte cgroup-BPF-Unterstützung des Kernels und gelten für alle Ports einer Adresse.
Beschränken Sie Ports über die Firewall des Hosts.
Prüfen Sie die Empfänger von Inferenzanfragen, Client-Antworten, Protokollen und Backups gesondert.
Für statische Namensauflösung setzen Sie `network.operator.hostResolver = false` und tragen die Hostnamen des Ausstellers und der Modellserver in `networking.hosts` ein.

Jede Unit sieht ihre Closure, Volumes und Zugangsdaten.
Geben Sie zusätzliche Pfade für Skills oder lokale Quellen über `systemd.services.hivegent-backend.serviceConfig.BindReadOnlyPaths` frei.
Das Modul bindet ein eigenes `settings.data_dir` automatisch ein.

Die Websuche braucht einen Metasuchdienst.
Im Compose-Beispiel entfernt eine leere Liste `network.web.allowHosts` auch SearXNG und sein privates Netz.
SearXNG ist das voreingestellte Backend: Die Beispiel-`compose.yaml` startet dessen offizielles Image, und ein NixOS-Host kann `services.searx` auf Loopback betreiben.
OpenSERP funktioniert ebenfalls mit `tools.search_backend = "openserp"`, durchsucht allerdings nur das allgemeine Web und meldet kein Veröffentlichungsdatum.
Setzen Sie `tools.search_url` auf den Dienst, sonst bleibt `web_search` verborgen, und tragen Sie bei SearXNG `json` unter `search.formats` ein.
Aktivieren Sie `web_fetch` mit `network.web.allowHosts` oder in TOML mit `[security.web_urls] allow_hosts`.
Geben Sie einzelne Domains an oder verwenden Sie `"*"` für jede öffentliche Seite, die der Benutzer oder eine Suche genannt hat.
`web_fetch` lehnt eine URL ab, die das Modell selbst schreibt, damit auf einer Seite platzierte Anweisungen keine Gesprächsdaten in einer Anfrage hinausschleusen können.
Es behält keine Cookies, sodass keine Seite eine Sitzung sieht, die eine Anfrage einer anderen Unterhaltung begonnen hat.
Der Chat lädt nie ein Bild aus der Antwort des Modells und fragt nach, bevor er einen darin enthaltenen Link öffnet, sodass beides beim Anzeigen keine Daten preisgibt.

Um einen Betreiber-Endpunkt über einen Unix-Socket zu erreichen, ordnen Sie seinen Hostnamen unter `[network.unix_sockets]` zu, etwa mit `HIVEGENT_NETWORK__UNIX_SOCKETS='{"llmhop": "/run/llmhop/default.sock"}'`.
Ein Anbieter mit `base_url = "http://llmhop/v1"` verbindet sich dann mit dem Socket.
Web-Anfragen nutzen diese Zuordnung nie.
Ein Client des Betreibers erreicht nur die Origins der für ihn konfigurierten Endpunkte und lehnt eine Weiterleitung oder einen Pfad zu jedem anderen Host ab.
Das NixOS-Modul läuft als dynamischer Benutzer, geben Sie dem Socket daher eine eigene statische Gruppe (nicht `hivegent`) mit Modus `0660` und fügen Sie sie zu `systemd.services.hivegent-backend.serviceConfig.SupplementaryGroups` hinzu und binden Sie ihr Verzeichnis mit `BindPaths` in die Unit ein.

## Identitätsanbieter (OIDC)

Hivegent funktioniert mit jedem OIDC-Anbieter, etwa Rauthy, Keycloak, Authentik oder Auth0.
Der Browser liest Aussteller und Client-ID zur Laufzeit vom Backend, ein Neubau ist nicht nötig.
Die Content-Security-Policy des mitgelieferten Caddy lässt die App keinen anderen Host als die Origins des Anbieters erreichen, die Sie ausdrücklich nennen, meist den Origin des Ausstellers und jeden weiteren Origin, auf dem der Anbieter anmeldet.
Der Stapel nimmt sie als Liste `web.idpOrigins`, das NixOS-Modul als `services.hivegent.web.idpOrigins`, und `compose.yaml` hält sie in der Policy der Config `Caddyfile`.
Ohne Origin wäre die Anmeldung blockiert, daher lässt sich keines von beiden auswerten.

Das Backend nimmt ein Access-Token nur an, wenn es mit einem asymmetrischen Algorithmus signiert ist, den der Anbieter ankündigt (RS, PS, ES, EdDSA oder Ed25519), den konfigurierten Issuer und eine Audience aus `auth.audience` nennt, `exp` und `iat` enthält, seinen Client in `azp` oder `client_id` nennt und ein Access-Token ist, ausgewiesen durch den Header `typ: at+jwt` nach RFC 9068 oder den Claim `typ: Bearer` von Keycloak und Rauthy.
Ein ID-Token desselben Clients wird abgelehnt, daher muss ein Anbieter, der seine Access-Tokens auf keine der beiden Arten kennzeichnet, auf Tokens nach RFC 9068 umgestellt werden.
Das Discovery-Dokument des Anbieters muss denselben Issuer nennen und seine Schlüssel auf dem Origin des Issuers bereitstellen, Schema eingeschlossen.
Der MCP-Endpunkt prüft Tokens genauso, für die Audience `mcp.base_url`, genau so geschrieben wie konfiguriert, oder `mcp.client_id`.
Der mitgelieferte Caddy leitet `/mcp` und das OAuth-Discovery-Dokument des Endpunkts, `/.well-known/oauth-protected-resource/mcp`, weiter.
MCP-Clients registrieren sich selbst beim Identitätsanbieter über die dynamische Client-Registrierung (RFC 7591), die Rauthy unterstützt, und der Identitätsanbieter muss sie anbieten, da der Endpunkt Tokens nur prüft und keine eigenen OAuth-Routen bereitstellt.
Jeder Client ist dann unter einer eigenen ID und mit seinen eigenen Callbacks registriert, daher nennen die Tokens `mcp.base_url` als Audience, oder `mcp.client_id`, falls gesetzt.
Der Endpunkt beantwortet nur Anfragen, die den Host von `mcp.base_url` oder einen Loopback-Host nennen und von dessen Ursprung oder keinem kommen, von einem Loopback-Ursprung nur an einen Loopback-Host.
Ein Client im Browser, der von Loopback ausgeliefert wird, etwa der MCP Inspector, erhält gegen eine öffentliche `mcp.base_url` daher absichtlich 403, da sonst jede Seite auf Loopback ihn mit dem Token des Nutzers aufrufen könnte, während er einen Server auf Loopback erreicht.
Das Backend-Log nennt, warum es ein Token abgelehnt hat.

Für das mitgelieferte Rauthy:

1. Lesen Sie das einmalige Administrator-Passwort mit `docker compose logs auth`.
2. Melden Sie sich unter <http://auth.localhost:8081> an.
3. Legen Sie einen öffentlichen Client `hivegent-spa` mit PKCE (S256) an und setzen Sie Redirect-URI und erlaubten Ursprung auf `http://localhost:8080`.
4. Legen Sie Benutzer und optional Gruppen an.

### Gruppen und Rollen

Der Zugriff richtet sich nach den Token-Claims, die Ihr Anbieter in das Access-Token aufnehmen muss.

- Jeder Benutzer hat einen privaten Arbeitsbereich und liest den globalen (`/srv`), den nur Benutzer mit der Rolle `admin` schreiben.
- Gruppen stammen aus dem Claim `groups` oder den Claim-Pfaden, die `claims.groups` auflistet, etwa `[["groups"], ["custom", "groups"]]` für die statischen Claims, die ein Rauthy-Client unter `custom` verschachtelt.
  Ein Eintrag wie `engineering` gewährt den geteilten Arbeitsbereich, `engineering:read` oder `engineering:write` legt die Berechtigung fest.
- Die Rolle `admin` aus dem Claim `roles` oder den Pfaden, die `claims.roles` auflistet, gewährt Administratoraktionen wie Wartungsmodus und den Abgleich der Arbeitsbereiche.
  Keine HTTP-Route löscht die Daten einer anderen Person oder einer Gruppe, das geschieht nur auf dem Host.
  Löschungen des gesamten Deployments laufen auf dem Host mit `hivegent reset workspace`, `database` oder `factory` und verweigern sich, solange ein Server auf der Datenbank läuft.
  `hivegent reset user <id>` und `hivegent reset group <id>` löschen, was einer Person oder Gruppe gehört, während Benutzer ihre eigenen Daten unter Einstellungen, Account löschen.
  `hivegent export <id> <datei.zip>` schreibt alles, was einer Person gehört, in ein ZIP-Archiv, auch neben einem laufenden Server, vollständig oder gar nicht, und ersetzt ein vorhandenes Archiv nur mit `--force`, während Benutzer ihre eigenen Daten, alle oder einzelne Teile, unter Einstellungen, Account herunterladen.
  `hivegent reindex [--workspace <key>]` zerlegt und bettet die Dokumente aller Arbeitsbereiche oder eines einzigen neu ein, ohne einen Vektor wiederzuverwenden, und endet mit Status 1, wenn ein Dokument nicht indexiert werden konnte.
  `hivegent migrate` aktualisiert die Datenbank, was auch jeder Start tut.
  Diese drei Befehle laufen allein, nachdem sie wie ein Start abgeschlossen haben, was ein abgestürzter Server hinterließ, und die Datenbank aktualisiert haben, daher verweigern sie sich, solange ein Server auf der Datenbank läuft.
  Unter NixOS führt `hivegent-manage` die Befehle `reset`, `reindex` und `export` genau so aus, wie der Dienst läuft, mit seiner Umgebung, seinen Zugangsdaten und Daten, und stoppt den Server für `reset` und `reindex` und startet ihn danach wieder.
  Es läuft im Datenverzeichnis, dem einzigen, das der Dienst schreibt, daher landet ein relativer Archivpfad von `export` dort.
  `systemctl restart hivegent-backend` migriert, und `systemctl restart hivegent-fetch` lädt fehlende Modelle herunter.
  Es läuft als root mit dem dynamischen Benutzer, den Verzeichnissen und der Sandbox des Dienstes, über `systemd-run --pty --wait --collect`:

  ```sh
  sudo hivegent-manage reset group engineering
  ```

  In Containern führt ein einmaliger Container des Backend-Images den Befehl aus, da sein Entrypoint `hivegent` ist, und `reset`, `reindex` und `migrate` brauchen das dabei gestoppte Backend:

  ```sh
  docker compose stop backend
  docker compose run --rm backend reset group engineering
  docker compose start backend
  ```

  Pro Datenbank und Datenverzeichnis läuft ein Server, ein zweiter verweigert den Start.

  Eine aus der Konfiguration entfernte Quelle wird beim nächsten Start mit ihrem Spiegel gelöscht, außer sie hält Dateien, die ihre Quelle verloren hat und deren einzige Kopie der Spiegel ist.
  Eine solche Quelle bleibt, für alle Nutzer verborgen, erhalten und wird protokolliert, bis sie wieder konfiguriert oder mit `hivegent reset sources` gelöscht wird.

### Gruppenidentität und Umbenennen

Ein Eintrag im Gruppen-Claim ist entweder ein Objekt oder eine reine Zeichenkette.

Ein Objekt nach RFC 9068, `{"value": "<id>", "display": "<name>"}`, trennt Kennung und Anzeigename.
Die Kennung erscheint in Pfaden (`@<id>/notes.md`), daher bleibt der Arbeitsbereich beim Umbenennen erhalten.
So arbeiten Entra ID sowie Keycloak, Authentik, Okta oder Auth0 mit einem Claim-Mapper auf die Gruppen-ID.

Eine reine Zeichenkette, mehr kann Rauthy nicht ausgeben, ist Name und Kennung zugleich.
Beim Umbenennen einer solchen Gruppe bleiben ihre Dokumente unter dem alten Namen zurück.

## Skripte

Das Kommandozeilenwerkzeug `hivegent` administriert nur den Server auf seinem Host, seine früheren Client-Befehle `login`, `logout`, `upload`, `download`, `list`, `delete` und `whoami` wurden bewusst entfernt.
Skripte nutzen stattdessen die REST-API oder den MCP-Endpunkt, mit einem Zugriffstoken Ihres Identitätsanbieters, dessen Client in `auth.audience` steht.
Das Token einer Person aus dem Device Flow handelt als diese Person, eines aus dem Client Credentials Flow als eigener Benutzer seines Clients, dessen `sub` seinen privaten Arbeitsbereich benennt.
Der Client von `auth.service_client_id` erreicht nur die Chat-Route, nutzen Sie ihn daher nicht für Skripte.

```sh
ISSUER=https://auth.example.com/auth/v1
API=https://hivegent.example.com/api/v1
TOKEN_URL=$(xh $ISSUER/.well-known/openid-configuration | jq -r .token_endpoint)
TOKEN=$(xh --form POST $TOKEN_URL grant_type=client_credentials \
  client_id=hivegent-script client_secret=$CLIENT_SECRET | jq -r .access_token)

xh -A bearer -a $TOKEN GET "$API/directories/~"                                 # auflisten
xh -A bearer -a $TOKEN --form PUT "$API/documents/~/reports/q3.pdf" file@q3.pdf # hochladen
xh -A bearer -a $TOKEN GET "$API/documents/original/~/reports/q3.pdf" -o q3.pdf # herunterladen
xh -A bearer -a $TOKEN DELETE "$API/documents/~/reports/q3.pdf"                 # löschen
```

Pfade beginnen mit `~` für den privaten Arbeitsbereich, `@<gruppe>` für den einer Gruppe und `/srv` für den globalen.
Ein Upload antwortet mit einem Job, dem `GET /api/v1/jobs` folgt, bis das Dokument konvertiert und indiziert ist.
`POST /api/v1/changes` verschiebt, löscht und erstellt mehrere Dokumente und Verzeichnisse auf einmal, alle oder keine.
Mit `security.expose_api_docs` steht das Schema jeder Route unter `/api/v1/docs` bereit.

Ein MCP-Client wie die Python-Pakete `mcp` oder `fastmcp` verbindet sich mit derselben Art Token mit `mcp.base_url`, das ohne abschließenden Schrägstrich auf `/mcp` endet, und ruft die Tools `list_documents`, `read_document`, `write_document`, `move_documents` und `delete_documents` auf, wobei jede Änderung zuerst um Bestätigung bittet.

## Aktualisieren

```bash
docker compose pull
docker compose up -d
```

`HIVEGENT_TAG` legt die Version der Images fest, standardmäßig das Release, mit dem die `compose.yaml` gebaut wurde, sodass jedes Release seine eigenen Images lädt und nie ein `latest`, das sich bewegt, während die Images einzeln veröffentlicht werden.

Datenbankmigrationen laufen beim Start automatisch.
Der Index folgt Änderungen des Embedding-Modells, der Volltextkonfigurationen und der Chunking-Optionen beim nächsten Start von selbst, ebenso einem Update, das Dokumente anders zerlegt oder einbettet.
Lesen Sie vor einem Update die [Hinweise zum Upgrade](upgrading.md), da entfernte Einstellungen den Start des Servers verhindern.

## Mehrere Instanzen

Instanzen wie Produktion, Staging und Test sind unabhängig, wenn jede eine eigene Datenbank, ein eigenes Datenverzeichnis und einen eigenen OIDC-Client hat, da das Backend die Audiences von Tokens exakt prüft.
Pro Datenbank und Datenverzeichnis läuft ein Server, ein zweiter verweigert den Start.

Unter NixOS betreibt `nixosModules.instances` jede Instanz in einem Container mit dem unveränderten Hivegent-Modul, einer eigenen PostgreSQL und einem privaten Netz, während Caddy auf dem Host jede Domain mit TLS ausliefert:

```nix
{
  imports = [ hivegent.nixosModules.instances ];

  services.hivegent.instances.staging = {
    hostName = "staging.hivegent.example.com";
    hostAddress = "10.233.2.1";
    address = "10.233.2.2";
    config.services.hivegent = {
      network.operator.allowedAddresses = [ "192.0.2.10" ]; # Adresse von auth.example.com
      web.idpOrigins = [ "https://auth.example.com" ];
      settings = { /* wie bei einer einzelnen Instanz */ };
    };
    # Zugangsdaten-Dateien des Hosts, im Container sichtbar.
    container.bindMounts."/run/secrets/hivegent".hostPath = "/run/secrets/hivegent-staging";
  };
}
```

Namen haben höchstens 11 Zeichen, die Namen der Container.
Host-Operationen laufen im Container, etwa `sudo nixos-container run staging -- hivegent-manage reset sources`.
Andernorts läuft pro Instanz ein eigener Container-Stack mit eigener PostgreSQL und eigenem Volume.

## Hinweise für den Produktivbetrieb

- `secrets/` enthält jedes Geheimnis des Stapels, halten Sie sie daher so vertraulich wie seine Daten und sichern Sie sie mit ihnen, da Rauthy seine Daten ohne seine Schlüssel nicht lesen kann.
- PostgreSQL übernimmt die Passwörter aus `secrets/db.env` nur, wenn es sein Volume anlegt, ändern Sie eines später daher auch mit `ALTER ROLE`.
- Betreiben Sie den Stapel über HTTPS, über den Container `web` mit `web.tls`, dessen Zertifikat und Schlüssel Secrets sind, die Sie außerhalb des Stapels erneuern, und der dann HTTPS auf 8443 anbietet, oder einem eigenen Reverse-Proxy vor seinem einfachen HTTP auf 8080.
- Ein laufender Server hält einen PostgreSQL-Advisory-Lock auf Sitzungsebene, den `hivegent reset` prüft, daher muss ein PgBouncer vor der Datenbank Session Pooling nutzen, nicht Transaction oder Statement Pooling.
- Ein Server, der die Verbindung seiner Sperre verliert, beendet sich, und sein Dienst startet ihn neu, die NixOS-Unit mit einem Abstand von 5 bis 60 Sekunden, bis sie nach 5 Starts in 10 Minuten aufgibt, und Docker, das den Container neu startet (`unless-stopped`), während ein Stopp durch den Betrieb gestoppt bleibt.
