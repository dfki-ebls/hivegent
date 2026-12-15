"""Compaction of a run's history with exar, the summary asked as the next turn of the conversation's own request.

`exar.pydantic_ai.compaction` compacts a history past the threshold that
keeps room for an answer below the model's context window, one the window
refused, or one the compact button asks to compact, through pydantic-ai's compaction hook,
and sends later requests only the window from the summary on (see
"Compaction is a turn of the conversation" in ``backend/README.md``).  The
summary is one more turn of the conversation's own request, with its
instructions, tools, and model, so the provider answers everything ahead of
the prompt from its cache.  The prompt is asked in the run's language.
"""

from exar.pydantic_ai.compaction import SummaryCompaction, SummaryRetries
from pydantic_ai import RunContext
from pydantic_ai.capabilities import (
    TRANSIENT_MODEL_ERRORS,
    AbstractCapability,
    CompactionThreshold,
)

from ..config import model_settings
from ..llm import summary_model_settings, thinking_budget
from ..llm_config import LlmConfig
from ..shared.l10n import Localized
from .common import UserDeps

__all__ = ["COMPACT_PROMPT", "compaction_capabilities"]

# Section structure adapted from pi-mono (MIT), https://github.com/badlogic/pi-mono/blob/main/packages/coding-agent/src/core/compaction/compaction.ts
COMPACT_PROMPT = Localized(
    en="""\
Summarize the conversation as a handover note for continuing the work in a fresh context.

Use this exact structure, keeping every heading even where a section is empty:

## Goal
[What the user is trying to accomplish, in one or two sentences.]

## Constraints and decisions
- [Preferences, requirements, and choices made, each with its reason, otherwise "(none)"]

## Progress
### Done
- [Finished work and established findings, otherwise "(none)"]
### In progress
- [Work underway or partially applied, otherwise "(none)"]
### Blocked
- [Blockers, failures, and unknowns, otherwise "(none)"]

## Documents
- [Full workspace path: why it matters, otherwise "(none)"]

## Next steps
1. [The immediate concrete action, otherwise "(none)"]

Keep every section to terse bullets rather than prose, and reproduce workspace paths, quoted passages, names, and figures exactly as they appeared.
Answer from the conversation above alone, and do not call any tools.
Return only the summary, with no commentary around it.""",
    de="""\
Fasse die Konversation als Übergabenotiz zusammen, damit die Arbeit in einem frischen Kontext weitergehen kann.

Verwende genau diese Struktur und behalte jede Überschrift bei, auch wenn ein Abschnitt leer ist:

## Ziel
[Was die Benutzer:in erreichen möchte, in ein oder zwei Sätzen.]

## Vorgaben und Entscheidungen
- [Vorlieben, Anforderungen und getroffene Entscheidungen, jeweils mit Begründung, sonst „(keine)“]

## Fortschritt
### Erledigt
- [Abgeschlossene Arbeit und gesicherte Erkenntnisse, sonst „(keine)“]
### In Arbeit
- [Laufende oder teilweise umgesetzte Arbeit, sonst „(keine)“]
### Blockiert
- [Hindernisse, Fehlschläge und offene Fragen, sonst „(keine)“]

## Dokumente
- [Vollständiger Pfad im Arbeitsbereich: warum es wichtig ist, sonst „(keine)“]

## Nächste Schritte
1. [Die unmittelbar nächste konkrete Aktion, sonst „(keine)“]

Halte jeden Abschnitt in knappen Aufzählungspunkten statt in Fließtext, und übernimm Pfade im Arbeitsbereich, zitierte Passagen, Namen und Zahlen genau so, wie sie vorkamen.
Antworte allein aus der Konversation oben und ruf keine Tools auf.
Gib nur die Zusammenfassung zurück, ohne Kommentar drumherum.""",
)
"""The request, appended to the live conversation as its last user turn.

Written in the run's language: an English user turn at the end of a German
conversation would pull the summary, and every turn continuing from it, into
English.

Bounded by structure rather than by a word count, which would make the model
drop sections instead of tightening them.  The tools stay declared, so the
closing sentences are what holds the model back from calling one:
withdrawing them, or sending ``tool_choice='none'``, would rewrite the block
that sits ahead of the messages and throw away the prefix this path exists for.
A summary that calls one anyway is asked again with the tools withheld.
"""


def _prompt(ctx: RunContext[UserDeps]) -> str:
    return COMPACT_PROMPT[ctx.deps.language]


def compaction_capabilities(llm: LlmConfig) -> list[AbstractCapability[UserDeps]]:
    """The capabilities that compact a run on *llm*, ahead of its context window, after the window refused it, or on request.

    A run compacts ahead of a known window once a request would leave less than
    the run's thinking budget plus ``reserve_tokens``.  Its summary
    retries the errors a run's requests retry (``MODEL_RETRIES``).
    """
    summary = SummaryCompaction[UserDeps](
        prompt=_prompt,
        model_settings=summary_model_settings(llm),
        retries=SummaryRetries(retry_on=TRANSIENT_MODEL_ERRORS),
    )

    if llm.context_window is None:
        return [summary]

    reserve = thinking_budget(llm) + model_settings.llm.reserve_tokens

    return [CompactionThreshold(tokens=llm.context_window - reserve), summary]
