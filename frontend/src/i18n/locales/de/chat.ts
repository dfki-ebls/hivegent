import type { chat as en } from "@/i18n/locales/en/chat";
import type { Translation } from "@/i18n/translation";

export const chat = {
  layout: {
    documents: "Dokumente",
    documentsDescription: "Kontext und Dokumente durchsuchen",
    viewDocuments: "Dokumente anzeigen",
  },
  header: {
    chat: "Chat",
    history: "Verlauf",
    import: "Konversation aus JSON importieren",
    importFile: "Konversationsdatei importieren",
    compact: "Konversation komprimieren",
    export: "Konversation als JSON exportieren",
    newChat: "Neuer Chat",
  },
  sidebar: {
    imported: "Konversation importiert",
    approvalBlocked: "Verfügbar, sobald die aktuelle Antwort fertig ist.",
  },
  messages: {
    emptyTitle: "Frag zu deinen Dokumenten",
    emptyDescription:
      "Starte eine Konversation, um deine Dokumente zu durchsuchen und zu erkunden.",
    scrollToEnd: "Zum Ende scrollen",
    submitEdit: "Senden",
    editLabel: "Nachricht bearbeiten",
    attachedImage: "Angehängtes Bild",
  },
  reasoning: {
    thinking: "Denkt nach …",
    thought: "Nachgedacht",
    seconds: "{{count}} s",
  },
  steps: {
    took_one: "{{count}} Schritt ausgeführt",
    took_other: "{{count}} Schritte ausgeführt",
    failed: "{{count}} fehlgeschlagen",
    processing: "Wird verarbeitet …",
  },
  compaction: {
    compacted: "Konversation komprimiert",
  },
  steering: {
    queued_one: "{{count}} Nachricht in der Warteschlange",
    queued_other: "{{count}} Nachrichten in der Warteschlange",
    leaveTitle: "Wartende Nachrichten verwerfen?",
    leaveDescription_one:
      "Die für den Assistenten wartende Nachricht wurde noch nicht gesendet und geht beim Verlassen verloren.",
    leaveDescription_other:
      "Die {{count}} für den Assistenten wartenden Nachrichten wurden noch nicht gesendet und gehen beim Verlassen verloren.",
    leave: "Verlassen",
  },
  composer: {
    placeholder: "Frag zu deinen Dokumenten …",
    steerPlaceholder: "Konversation lenken …",
    submit: "Senden",
    stop: "Stoppen",
    dictate: "Diktieren",
    dictationUnavailable: "Spracherkennung ist auf diesem Gerät nicht verfügbar",
    dictationRecordInstead:
      "Spracherkennung auf dem Gerät ist nicht verfügbar, erneut klicken, um aufzunehmen und auf dem Server zu transkribieren",
    attachImageHint: "Hänge ein Bild an, das sich der Assistent ansehen soll",
    removeAttachment: "{{name}} entfernen",
    removeImage: "Bild entfernen",
    removeFilter: "{{name}} aus dem Filter entfernen",
    skillSuggestions: "Skills",
    attachmentErrors: {
      vision: "Das gewählte Modell nimmt keine Bilder an.",
      accept:
        "Du kannst nur Bilder anhängen. Lade andere Dokumente in deinen Arbeitsbereich hoch, dort kann der Assistent sie durchsuchen.",
      maxFileSize: "Bilder müssen kleiner als {{size}} sein.",
      maxFiles_one:
        "Du kannst höchstens {{count}} Bild anhängen, da der Modellserver pro Anfrage nicht mehr annimmt.",
      maxFiles_other:
        "Du kannst höchstens {{count}} Bilder anhängen, da der Modellserver pro Anfrage nicht mehr annimmt.",
    },
  },
  suggestions: {
    explore: {
      label: "Meine Dokumente erkunden",
      prompt:
        "Sieh dir die Arbeitsbereiche an, auf die ich zugreifen kann, und fasse in wenigen Sätzen zusammen, welche Themen und Arten von Dokumenten sie enthalten. Schlage mir dann drei konkrete Fragen oder Aufgaben vor, bei denen du mir damit helfen kannst, und frag mich, womit wir anfangen sollen.",
    },
    resume: {
      label: "Weitermachen, wo ich aufgehört habe",
      prompt:
        "Sieh dir meine letzten Konversationen an und was du über mich weißt, und fasse kurz zusammen, woran ich gearbeitet habe. Frag mich dann, welchen dieser Fäden ich fortsetzen oder ob ich etwas Neues beginnen möchte.",
    },
    attention: {
      label: "Was braucht meine Aufmerksamkeit?",
      prompt:
        "Durchsuche meine Dokumente nach offenen Aufgaben, anstehenden Fristen und ungelösten Problemen. Liste kurz die dringendsten mit dem jeweiligen Dokument auf und frag mich dann, welches wir uns zuerst ansehen sollen.",
    },
  },
  conversations: {
    loading: "Konversationen werden geladen …",
    untitled: "Ohne Titel",
    titleLabel: "Titel der Konversation",
    editTitle: "Titel bearbeiten",
    generateTitle: "Titel mit KI erzeugen",
    delete: "Konversation löschen",
    search: "Konversationen durchsuchen …",
    emptyTitle: "Noch keine Konversationen",
    emptyDescription: "Starte einen neuen Chat, um loszulegen",
    noMatchesTitle: "Keine passenden Konversationen",
    noMatchesDescription: "Versuche es mit einem anderen Suchbegriff",
    deleteTitle: "Konversation löschen?",
    deleteNamed:
      "„{{title}}“ und alle Nachrichten darin werden endgültig gelöscht. Du kannst diese Aktion nicht widerrufen.",
    deleteUnnamed:
      "Diese Konversation und alle Nachrichten darin werden endgültig gelöscht. Du kannst diese Aktion nicht widerrufen.",
  },
  disclosure: {
    notice: "Hivegent ist eine KI und kann Fehler machen. Überprüfe die Antworten bitte.",
  },
  transparency: {
    title: "Hivegent-Text prüfen",
    description:
      "Prüfe einen Text auf das nicht wahrnehmbare Wasserzeichen von Hivegent. Der Text wird nur für diese Prüfung verarbeitet und nicht gespeichert.",
    textLabel: "Text",
    textDescription:
      "Längere, unveränderte Texte verbessern die Erkennung, aber keine Länge garantiert ein positives Ergebnis. Bei weniger als {{tokens}} ausgewerteten Tokens (Wortbausteine, Wiederholungen zählen unter Umständen nur einmal) ist ein negatives Ergebnis nicht aussagekräftig. Bearbeitung oder Übersetzung können das Wasserzeichen beschädigen, daher beweist ein negatives Ergebnis nie, dass ein Mensch den Text verfasst hat.",
    placeholder: "Füge den zu prüfenden Text ein …",
    resultLabel: "Ergebnis",
    resultDescription:
      "Basiert auf einem nicht wahrnehmbaren Textwasserzeichen. Der signierte Bericht enthält nur einen SHA-256-Hash des eingereichten Texts und Metadaten des Detektors.",
    contact: "Qualifizierte externe Prüfer:innen können unter <email /> Zugang anfordern.",
    download: "Signierten Bericht herunterladen",
    verify: "Text prüfen",
    verifying: "Wird geprüft …",
  },
  citation: {
    openDocument: "Aktuelles Dokument öffnen",
    openEvidence: "Erfasste Zeilen öffnen",
    evidenceDescription:
      "{{position}} aus der Tool-Ausgabe, die mit dieser Konversation gesichert wurde. Der Dokumentlink öffnet separat die aktuelle Version im Arbeitsbereich.",
    capturedBy: "Erfasst durch {{source}}",
  },
  ragold: {
    action: "An RAGold übertragen",
    description:
      "Mache aus dieser Antwort einen Goldstandard-Eintrag mit seinen Dokumenten. Nichts ist vorausgewählt, wähle also jede Art und jede Einstufung selbst.",
    query: "Frage",
    queryDescription:
      "Formuliere die Frage so, wie ein Nutzer sie in ein Chat-System eingeben würde.",
    questionType: "Art der Frage",
    questionTypeDescription: "Was braucht es, um die Frage zu beantworten?",
    answerability: "Können die Dokumente sie beantworten?",
    choose: "Auswählen …",
    questionTypes: {
      simple: {
        label: "Ein einzelner Fakt",
        description: "Wann wurde das Werk in Hamburg eröffnet?",
      },
      simple_w_condition: {
        label: "Ein einzelner Fakt unter einer Bedingung",
        description: "Was kostete die jährliche Wartung im Jahr 2023?",
      },
      comparison: {
        label: "Zwei Dinge vergleichen",
        description: "Welche der beiden Pumpen verbraucht weniger Energie?",
      },
      aggregation: {
        label: "Über mehrere Stellen zählen oder summieren",
        description: "Wie viele Standorte betreibt das Unternehmen in Deutschland?",
      },
      set: {
        label: "Alles Zutreffende auflisten",
        description: "Welche Abteilungen nehmen am Pilotprojekt teil?",
      },
      "multi-hop": {
        label: "Mehrere Fakten nacheinander verknüpfen",
        description: "Wer leitet die Abteilung, die für das Pilotprojekt zuständig ist?",
      },
      "post-processing": {
        label: "Gefundenes berechnen oder umformen",
        description: "Wie viele Tage läuft der Vertrag noch?",
      },
      false_premise: {
        label: "Die Frage setzt etwas Falsches voraus",
        description: "Warum wurde das Pilotprojekt eingestellt? (Es wurde nie eingestellt.)",
      },
    },
    answerabilities: {
      answerable: {
        label: "Vollständig beantwortbar",
        description: "Die Dokumente enthalten alles für eine vollständige Antwort.",
      },
      partial: {
        label: "Teilweise beantwortbar",
        description: "Die Dokumente beantworten nur einen Teil der Frage.",
      },
      unanswerable: {
        label: "Nicht beantwortbar",
        description:
          "Die Dokumente enthalten die Antwort nicht. Die ideale Antwort sollte das sagen.",
      },
    },
    passages: "Passagen",
    passagesDescription:
      "Markiere die Stellen deiner Dokumente, auf die es für die Frage ankommt, und stufe jede ein.",
    noPassages: "Noch keine Passagen.",
    grade: "Wie relevant ist diese Passage?",
    grades: {
      needed: { label: "Notwendig", description: "Wird für die Antwort zwingend gebraucht." },
      helpful: {
        label: "Hilfreich",
        description: "Liefert nützlichen Kontext, ist aber nicht zwingend.",
      },
      irrelevant: { label: "Irrelevant", description: "Hilft nicht, die Frage zu beantworten." },
      misleading: {
        label: "Irreführend",
        description: "Wirkt relevant, würde aber zu einer falschen Antwort führen.",
      },
    },
    gradeMissing: "Wähle, wie relevant diese Passage ist.",
    noLocation: "Ohne Fundstelle",
    stalePassage:
      "Das Dokument hat sich geändert, seit die Antwort diesen Text zitiert hat, und enthält ihn nicht mehr. Markiere die Passage erneut oder entferne sie.",
    noDocuments:
      "Noch keine Dokumente. Zitierte Dokumente und Webseiten erscheinen hier, und Dokumente lassen sich aus dieser Konversation oder einer Sammlung hinzufügen.",
    searchDocuments: "Dokumente durchsuchen …",
    used: "In dieser Konversation verwendet",
    noMatches: "Keine passenden Dokumente",
    addPassages: "Passagen hinzufügen",
    passageDescription:
      "Markiere Text aus {{document}} und stufe ihn dann ein. Mehrere Passagen lassen sich nacheinander hinzufügen.",
    passageCount_one: "{{count}} Passage aus diesem Dokument",
    passageCount_other: "{{count}} Passagen aus diesem Dokument",
    close: "Fertig",
    removeDocument: "Dokument und seine Passagen entfernen",
    removePassage: "Passage entfernen",
    response: "Ideale Antwort",
    responseDescription:
      "Schreibe die Antwort, die das Chat-System geben sollte, und markiere dann Wörter darin, um sie als Kernaussagen festzulegen.",
    keyFacts: "Kernaussagen",
    keyFactsDescription: "Die Teile der Antwort, die eine gute Antwort enthalten muss.",
    noKeyFacts: "Noch keine Kernaussagen.",
    importance: "Wichtigkeit",
    importances: {
      must: {
        label: "Muss erwähnt werden",
        description: "Ohne diesen Fakt ist die Antwort unvollständig.",
      },
      nice: {
        label: "Sollte erwähnt werden",
        description: "Verbessert die Antwort, ist aber optional.",
      },
    },
    removeKeyFact: "Kernaussage entfernen",
    staleKeyFact:
      "Kommt in der Antwort nicht mehr vor. Entferne sie oder stelle den Wortlaut wieder her.",
    notes: "Anmerkungen (optional)",
    notesDescription:
      "Besonderheiten wie mehrdeutige Begriffe, Zeitabhängigkeit oder ungewöhnliche Formulierungen.",
    required: "Bitte fülle dieses Feld aus.",
    transfer: "Übertragen",
    done_one: "RAGold hat {{count}} Eintrag importiert",
    done_other: "RAGold hat {{count}} Einträge importiert",
    popupBlocked:
      "Der Browser hat den RAGold-Tab blockiert. Erlaube Pop-ups für diese Seite und versuche es erneut.",
    timeout:
      "RAGold hat unter {{origin}} nicht geantwortet. Prüfe, ob es dort ohne Weiterleitung erreichbar ist.",
    origin:
      "RAGold hat von {{detail}} statt von {{origin}} geantwortet. Seine eingestellte URL darf nicht weiterleiten.",
    incompatible:
      "RAGold unter {{origin}} liest das Format nicht, das Hivegent sendet. Aktualisiere RAGold.",
    closed: "Der RAGold-Tab wurde geschlossen, bevor der Import abgeschlossen war.",
    rejected: "RAGold hat den Import abgelehnt: {{detail}}",
  },
  image: {
    unavailable: "[Bild nicht verfügbar: {{src}}]",
  },
  tools: {
    names: {
      answer_task: "Aufgabe beantworten",
      apply_changes: "Änderungen anwenden",
      ask_user: "Rückfragen",
      cancel_task: "Aufgabe abbrechen",
      check_task: "Aufgabe prüfen",
      complete: "Modell fragen",
      decide: "Entscheiden",
      delegate_task: "Aufgabe delegieren",
      delete_documents: "Dokumente löschen",
      edit_document: "Dokument bearbeiten",
      get_conversation: "Konversation lesen",
      grep: "Text suchen",
      jq: "JSON abfragen",
      judge: "Beurteilen",
      list_conversations: "Konversationen auflisten",
      list_documents: "Dokumente auflisten",
      list_tasks: "Aufgaben auflisten",
      load_skill: "Skill laden",
      maintain_case_base: "Fallbasis pflegen",
      message_task: "Aufgabe anweisen",
      move_documents: "Dokumente verschieben",
      query_table: "Tabellen abfragen",
      read_binary_document: "Binärdateien lesen",
      read_document: "Dokumente lesen",
      read_memory: "Gedächtnis lesen",
      read_skill_file: "Skill-Datei lesen",
      retain_cases: "Fälle übernehmen",
      run_python: "Python ausführen",
      search: "Semantische Suche",
      search_conversation: "Konversation durchsuchen",
      similar_cases: "Ähnliche Fälle",
      web_fetch: "Webseiten abrufen",
      web_search: "Websuche",
      write_document: "Dokument schreiben",
      write_memory: "Gedächtnis schreiben",
    },
    status: {
      running: "Läuft",
      stopped: "Gestoppt",
      failed: "Fehlgeschlagen",
      denied: "Abgelehnt",
      approved: "Erlaubt",
      awaitingApproval: "Wartet auf Erlaubnis",
    },
    sections: {
      parameters: "Parameter",
      result: "Ergebnis",
    },
    approval: {
      question: "Darf der Assistent <bold>{{tool}}</bold> ausführen?",
      approve: "Erlauben",
      deny: "Ablehnen",
      approved: "Erlaubt",
      denied: "Abgelehnt",
      pending_one: "{{count}} Aktion wartet auf deine Erlaubnis.",
      pending_other: "{{count}} Aktionen warten auf deine Erlaubnis.",
      approveAll: "Alle erlauben",
      denyAll: "Alle ablehnen",
      note: "Anweisung für den Assistenten zu {{call}} (optional)",
      notePlaceholder: "Was soll der Assistent als Nächstes oder anders machen?",
      sharedNote: "Anweisung für alle Aktionen (optional)",
      yourNote: "Deine Anweisung:",
      progress: "{{decided}} von {{count}} entschieden",
      submit: "Entscheidungen senden",
    },
    ask: {
      answered: "Beantwortet",
      recommended: "Empfohlen",
      other: "Andere",
      otherPlaceholder: "Eigene Antwort eingeben",
      note: "Hinweis für den Assistenten (optional)",
      notePlaceholder: "Was der Assistent beachten soll",
      yourNote: "Dein Hinweis:",
      progress: "Frage {{current}} von {{count}}",
      unanswered: "Wähle oder tippe eine Antwort, um fortzufahren.",
      previous: "Zurück",
      next: "Weiter",
      dismiss: "Verwerfen",
      submit: "Antworten senden",
      dismissed: "Verworfen",
    },
    mutations: {
      titleWithPath: "{{tool}} · {{name}}",
      modes: {
        replace: "Ersetzen",
        create: "Erstellen",
        append: "Anhängen",
        prepend: "Voranstellen",
      },
      emptyContent: "Das Dokument wird leer geschrieben.",
    },
    subagent: {
      showTasks: "In Aufgaben anzeigen",
    },
    binary: {
      pages_one: "Seite {{pages}}",
      pages_other: "Seiten {{pages}}",
      frames_one: "{{count}} Frame ausgewertet",
      frames_other: "{{count}} Frames ausgewertet",
      duration: "{{duration}} s",
      previewUnavailable: "Vorschau nicht verfügbar",
    },
    runPython: {
      titleWithScript: "{{tool}} · {{script}}",
      viewSource: "Quelltext anzeigen",
      sourceDescription:
        "Das Skript in seiner aktuell gesicherten Form. Es wird bei jeder Ausführung neu gelesen, eine spätere Änderung kann also von der Version abweichen, die dieser Aufruf ausgeführt hat.",
      inlineProgram: "Inline-Programm",
      noProgram: "Es wurde weder Python-Code noch ein Skriptpfad angegeben.",
      printed: "Ausgabe",
      returned: "Rückgabewert",
      noOutput: "Das Programm hat nichts ausgegeben und keinen Wert zurückgegeben.",
      applied_one: "{{count}} Änderung am Arbeitsbereich angewendet.",
      applied_other: "{{count}} Änderungen am Arbeitsbereich angewendet.",
      staged_one: "{{count}} Änderung vorgemerkt. Nichts ändert sich, bis du zustimmst.",
      staged_other: "{{count}} Änderungen vorgemerkt. Nichts ändert sich, bis du zustimmst.",
      hostCalls_one: "{{count}} Funktionsaufruf",
      hostCalls_other: "{{count}} Funktionsaufrufe",
      callFailed: "fehlgeschlagen: {{error}}",
    },
    changeset: {
      created: "{{path}} erstellt",
      updated: "{{path}} geändert",
      moved: "{{source}} nach {{destination}} verschoben",
      deleted: "{{path}} gelöscht",
      mkdir: "Ordner {{path}} erstellt",
      replaces: "ersetzt",
      reasons: {
        add: "Fall {{key}} hinzufügen",
        addNew: "Neuen Fall hinzufügen",
        update: "Fall {{key}} aktualisieren",
        remove: "Fall {{key}} entfernen",
      },
      question_one: "Darf der Assistent diese Änderung an deinem Arbeitsbereich anwenden?",
      question_other:
        "Darf der Assistent diese {{count}} Änderungen an deinem Arbeitsbereich anwenden?",
    },
  },
} as const satisfies Translation<typeof en>;
