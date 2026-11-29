import { z } from "zod";

import { isWorkspacePath } from "@/api/documents";
import type { FetchedChunk, FetchedDocument } from "@/lib/chunks";
import { parseCitations, resolveCitation } from "@/lib/citations";
import { stripVoidTags } from "@/lib/normalize-void-tags";
import { formatWebUrl, isWebUrl } from "@/lib/utils";
import { chunksForDocument } from "@/stores/fetched-documents-store";

/** CRAG question types (Yang et al. 2024, https://doi.org/10.52202/079017-0335). */
export const QUESTION_TYPES = [
  "simple",
  "simple_w_condition",
  "comparison",
  "aggregation",
  "set",
  "multi-hop",
  "post-processing",
  "false_premise",
] as const;
type QuestionType = (typeof QUESTION_TYPES)[number];

/** MTRAG answerability (Katsis et al. 2025, arXiv 2501.03468). */
export const ANSWERABILITIES = ["answerable", "partial", "unanswerable"] as const;
type Answerability = (typeof ANSWERABILITIES)[number];

export const PASSAGE_GRADES = ["needed", "helpful", "irrelevant", "misleading"] as const;
export type PassageGrade = (typeof PASSAGE_GRADES)[number];

export const KEY_FACT_IMPORTANCES = ["must", "nice"] as const;

/** A document as the passage picker shows it, mirroring `hivegent.ragold.RagoldSource`. */
export const RagoldSourceSchema = z.object({
  /** The name of the file the archive ships. */
  name: z.string(),
  /** The plain text of the document's markdown, which passages are cut from as is. */
  text: z.string(),
  /** Per line of *text*, the first and last markdown line it renders, one-based and inclusive. */
  lines: z.array(z.tuple([z.int(), z.int()])),
  /** Per line of *text*, the lines of the shipped file it is, null unless they locate passages exactly. */
  fileLines: z.array(z.tuple([z.int(), z.int()])).nullable(),
});
export type RagoldSource = z.infer<typeof RagoldSourceSchema>;

/** The RAGold format version the transfer ships. */
const FORMAT_VERSION = 4;

/** Text the backend accepts, trimmed and not blank. */
const TextSchema = z.string().trim().min(1);

const LineLocationSchema = z.strictObject({
  type: z.literal("line"),
  from: z.int().positive(),
  to: z.int().positive(),
});

const PassageSchema = z.strictObject({
  text: TextSchema,
  grade: z.enum(PASSAGE_GRADES),
});

const FilePassageSchema = PassageSchema.extend({ location: LineLocationSchema.optional() });

/**
 * A passage of the lines a reply cites, mirroring `hivegent.ragold.RagoldCitedPassage`: the captured
 * text as the picker shows it, located only while the document still holds it at those lines.
 */
export const RagoldCitedPassageSchema = FilePassageSchema.omit({ grade: true });
export type RagoldCitedPassage = z.infer<typeof RagoldCitedPassageSchema>;

/** Markdown lines a reply cites from *from* on, as the tool output the model saw captured them. */
export interface RagoldExcerpt {
  from: number;
  text: string;
}

/** A workspace document, which the archive ships with its file. */
const FileReferenceSchema = z.strictObject({ kind: z.literal("file"), path: z.string() });

/** An absolute http or https URL of any host, which a cited web page has. */
const WebUrlSchema = z.url().refine(isWebUrl, "Expected an HTTP(S) URL.");

/** A cited web page, which the archive ships as a document without file. */
const WebReferenceSchema = z.strictObject({
  kind: z.literal("web"),
  url: WebUrlSchema,
  name: TextSchema,
});

const DocumentSchema = z.discriminatedUnion("kind", [
  FileReferenceSchema.extend({ passages: z.array(FilePassageSchema) }),
  WebReferenceSchema.extend({ passages: z.array(PassageSchema) }),
]);

const KeyFactSchema = z.strictObject({
  text: TextSchema,
  importance: z.enum(KEY_FACT_IMPORTANCES),
});
type RagoldKeyFact = z.infer<typeof KeyFactSchema>;

/**
 * The body of `POST /conversations/{id}/ragold`, mirroring `hivegent.ragold.RagoldRequest`:
 * one reply as a RAGold entry with the documents it ships, every key fact verbatim in the response.
 */
export const RagoldRequestSchema = z
  .strictObject({
    query: TextSchema,
    response: TextSchema,
    questionType: z.enum(QUESTION_TYPES),
    answerability: z.enum(ANSWERABILITIES),
    messageId: z.string().min(1),
    keyFacts: z.array(KeyFactSchema),
    notes: TextSchema.optional(),
    documents: z.array(DocumentSchema),
  })
  .superRefine(
    ({ response, keyFacts }, ctx) => {
      for (const [index, { text }] of keyFacts.entries()) {
        if (!response.includes(text)) {
          ctx.addIssue({ code: "custom", path: ["keyFacts", index, "text"], message: "stale" });
        }
      }
    },
    // Checked while other fields are missing, as long as the two it reads are valid.
    {
      when: ({ issues }) =>
        !issues.some(({ path }) => path?.[0] === "response" || path?.[0] === "keyFacts"),
    },
  );
export type RagoldRequest = z.infer<typeof RagoldRequestSchema>;

/** A document of a draft without its passages, the workspace document or web page they are cut from. */
export type RagoldReference =
  | z.infer<typeof FileReferenceSchema>
  | z.infer<typeof WebReferenceSchema>;

/**
 * A passage being edited, whose grade stays unset until the user picks it.
 * Only passages of workspace documents have a location.
 */
export type RagoldDraftPassage = Omit<z.infer<typeof FilePassageSchema>, "grade"> & {
  grade: PassageGrade | null;
};

/** A document being edited with its passages. */
export type RagoldDraftDocument = RagoldReference & { passages: RagoldDraftPassage[] };

/** An entry being edited, whose classification and grades stay unset until the user picks them. */
export interface RagoldDraft {
  query: string;
  response: string;
  questionType: QuestionType | null;
  answerability: Answerability | null;
  notes: string;
  keyFacts: RagoldKeyFact[];
  /** The documents the archive ships, each with its passages. */
  documents: RagoldDraftDocument[];
}

/** Why a draft is not sent yet, by the dotted path of the field, such as `documents.0.passages.0.grade`. */
export type DraftIssue = "required" | "gradeMissing" | "staleKeyFact";

function draftIssue({ code, path }: z.core.$ZodIssue): DraftIssue {
  if (code === "custom" && path[0] === "keyFacts") return "staleKeyFact";

  return path.at(-1) === "grade" ? "gradeMissing" : "required";
}

/** *draft* of the reply *messageId* as the request, or the issues that keep it from being sent. */
export function checkDraft(
  draft: RagoldDraft,
  messageId: string,
): { request: RagoldRequest | null; issues: ReadonlyMap<string, DraftIssue> } {
  const { notes, ...rest } = draft;
  const result = RagoldRequestSchema.safeParse({
    ...rest,
    messageId,
    ...(notes.trim() && { notes }),
  });

  if (result.success) return { request: result.data, issues: new Map() };

  return {
    request: null,
    issues: new Map(
      result.error.issues.map((issue): [string, DraftIssue] => [
        issue.path.join("."),
        draftIssue(issue),
      ]),
    ),
  };
}

/** Where *document* is found, its workspace path or URL. */
export function documentLocator(document: RagoldReference): string {
  return document.kind === "file" ? document.path : document.url;
}

/** Whether *a* and *b* refer to the same document. */
export function sameDocument(a: RagoldReference, b: RagoldReference): boolean {
  return a.kind === b.kind && documentLocator(a) === documentLocator(b);
}

/** *draft* with *document* added if missing. */
export function withDocument(draft: RagoldDraft, document: RagoldReference): RagoldDraft {
  return draft.documents.some((item) => sameDocument(item, document))
    ? draft
    : { ...draft, documents: [...draft.documents, { ...document, passages: [] }] };
}

/**
 * *draft* with *passage* of *document* added, along with the document, where a passage of
 * the same text and location takes the new grade, if it has one, instead of repeating.
 * As in RAGold, a passage without location stands for any, and the existing one keeps its own or takes the new.
 */
export function withPassage(
  draft: RagoldDraft,
  document: RagoldReference,
  passage: RagoldDraftPassage,
): RagoldDraft {
  const merge = (passages: RagoldDraftPassage[]): RagoldDraftPassage[] => {
    const index = passages.findIndex(
      ({ text, location }) =>
        text === passage.text &&
        (!location ||
          !passage.location ||
          (location.from === passage.location.from && location.to === passage.location.to)),
    );
    const existing = passages[index];

    if (!existing) return [...passages, passage];

    const location = existing.location ?? passage.location;

    return passages.with(index, {
      ...existing,
      grade: passage.grade ?? existing.grade,
      ...(location && { location }),
    });
  };
  const next = withDocument(draft, document);

  return {
    ...next,
    documents: next.documents.map((item) =>
      sameDocument(item, document) ? { ...item, passages: merge(item.passages) } : item,
    ),
  };
}

/** *draft* with *fact* added, replacing a key fact with its text. */
export function withKeyFact(draft: RagoldDraft, fact: RagoldKeyFact): RagoldDraft {
  const index = draft.keyFacts.findIndex((item) => item.text === fact.text);

  return {
    ...draft,
    keyFacts: index === -1 ? [...draft.keyFacts, fact] : draft.keyFacts.with(index, fact),
  };
}

/** The plain text lines *first* to *last* of *source* cover, located when its file lines are exact. */
function excerpt(
  source: RagoldSource,
  text: string,
  first: number,
  last: number,
): Omit<RagoldDraftPassage, "grade"> {
  const start = source.fileLines?.[first];
  const end = source.fileLines?.[last];

  return start && end ? { text, location: { type: "line", from: start[0], to: end[1] } } : { text };
}

/** The number of line breaks among the characters *start* to *end* of *text*. */
function lineBreaks(text: string, start: number, end: number): number {
  let count = 0;

  for (
    let index = text.indexOf("\n", start);
    index !== -1 && index < end;
    index = text.indexOf("\n", index + 1)
  ) {
    count++;
  }

  return count;
}

/** The passage that the characters *start* to *end* of the text of *source* select. */
export function selectedPassage(
  source: RagoldSource,
  start: number,
  end: number,
): RagoldDraftPassage {
  const first = lineBreaks(source.text, 0, start);
  const last = first + lineBreaks(source.text, start, end);

  return { grade: null, ...excerpt(source, source.text.slice(start, end), first, last) };
}

/** What a reply cites, keeping only what the captured tool outputs support, as a citation chip resolves it. */
export interface Cited {
  /** The captured markdown lines of each workspace document. */
  excerpts: Map<string, RagoldExcerpt[]>;
  /**
   * The captured text of each web page: the lines a citation names,
   * or the search results of a citation that names none.
   */
  snippets: Map<string, string[]>;
}

export function citedSources(
  reply: string,
  documents: ReadonlyMap<string, FetchedDocument>,
  chunks: ReadonlyMap<string, FetchedChunk>,
  workspaces: readonly { scope: string }[],
): Cited {
  const cited: Cited = { excerpts: new Map(), snippets: new Map() };

  for (const [src, group] of Map.groupBy(parseCitations(reply), ({ src }) => src)) {
    if (!src) continue;

    const document = documents.get(src);
    const documentChunks = document ? chunksForDocument(document, chunks) : [];
    const resolved = group.map(({ line }) => resolveCitation(documentChunks, line));

    if (isWebUrl(src)) {
      const results = documentChunks.flatMap((chunk) =>
        chunk.position.type === "web_result" ? [chunk.content] : [],
      );

      cited.snippets.set(
        src,
        resolved.flatMap((positions) =>
          positions.length > 0
            ? positions.flatMap(({ evidence }) => evidence.map(({ text }) => text))
            : results,
        ),
      );
    } else if (document && isWorkspacePath(src, workspaces)) {
      cited.excerpts.set(
        src,
        resolved
          .flat()
          .flatMap(({ evidence }) =>
            evidence.map(({ startLine, text }) => ({ from: startLine, text })),
          ),
      );
    }
  }

  return cited;
}

/**
 * The entry a reply prefills: its text without tags, and as passages the
 * *passages* cut from what each cited workspace document's captured lines
 * show, and the cited *snippets* of each web page.
 */
export function draftFromReply(
  query: string,
  reply: string,
  passages: ReadonlyMap<string, readonly RagoldCitedPassage[]>,
  snippets: ReadonlyMap<string, readonly string[]>,
): RagoldDraft {
  let draft: RagoldDraft = {
    query: query.trim(),
    response: stripVoidTags(reply).trim(),
    questionType: null,
    answerability: null,
    notes: "",
    keyFacts: [],
    documents: [],
  };

  for (const [path, cut] of passages) {
    const document = { kind: "file", path } as const;
    draft = withDocument(draft, document);

    for (const passage of cut) {
      draft = withPassage(draft, document, { ...passage, grade: null });
    }
  }

  for (const [url, texts] of snippets) {
    const document = { kind: "web", url, name: formatWebUrl(url) } as const;
    draft = withDocument(draft, document);

    for (const snippet of texts) {
      const text = snippet.trim();
      if (text) draft = withPassage(draft, document, { text, grade: null });
    }
  }

  return draft;
}

/** Where the transfer opens RAGold, its `#import` route. */
export function ragoldImportUrl(ragoldUrl: string): URL {
  const url = new URL(ragoldUrl);
  url.hash = "import";

  return url;
}

const ReadySchema = z.strictObject({ type: z.literal("ragold:ready"), versions: z.array(z.int()) });

const ResultSchema = z.discriminatedUnion("ok", [
  z.strictObject({ type: z.literal("ragold:result"), ok: z.literal(true), count: z.int() }),
  z.strictObject({ type: z.literal("ragold:result"), ok: z.literal(false), error: z.string() }),
]);

/** The messages RAGold sends its opener, as `src/lib/transfer.ts` of RAGold defines them. */
const RagoldMessageSchema = z.discriminatedUnion("type", [ReadySchema, ResultSchema]);

/** Any message that claims to be RAGold's, so one it does not understand fails loudly. */
const EnvelopeSchema = z.object({ type: z.enum(["ragold:ready", "ragold:result"]) });

/**
 * Why a transfer failed after the archive was requested: no answer, an answer
 * from another origin, a RAGold that reads another format, a closed tab, or a
 * refused import. *origin* is where RAGold was expected, *detail* what it said.
 */
export class RagoldTransferError extends Error {
  constructor(
    readonly reason: "timeout" | "origin" | "incompatible" | "closed" | "rejected",
    readonly origin: string,
    readonly detail = "",
  ) {
    super(`RAGold transfer to ${origin} failed: ${reason} ${detail}`.trim());
  }
}

const READY_TIMEOUT_MS = 30_000;
const CLOSED_POLL_MS = 500;

/**
 * Hand the archive *zip* resolves to over to RAGold in *tab*, once it reports
 * ready for format version 4 from *origin*, and resolve with the number of
 * entries it imported.
 *
 * The tab closes whenever it would wait for nothing: the archive fails, RAGold
 * stays silent, answers from another origin, or reads another format.
 */
export function sendToRagold(tab: Window, origin: string, zip: Promise<Blob>): Promise<number> {
  const { promise, resolve, reject } = Promise.withResolvers<number>();

  const fail = (reason: RagoldTransferError["reason"], detail?: string) => {
    tab.close();
    finish(new RagoldTransferError(reason, origin, detail));
  };

  const onMessage = (event: MessageEvent<unknown>) => {
    if (event.source !== tab) return;

    const envelope = EnvelopeSchema.safeParse(event.data);
    if (!envelope.success) return;

    if (event.origin !== origin) {
      fail("origin", event.origin);
      return;
    }

    const message = RagoldMessageSchema.safeParse(event.data);

    if (!message.success) {
      fail("incompatible");
      return;
    }

    const { data } = message;

    // A reloaded tab announces itself again and gets the archive again.
    if (data.type === "ragold:ready") {
      if (!data.versions.includes(FORMAT_VERSION)) {
        fail("incompatible");
        return;
      }

      clearTimeout(timeout);
      void zip.then(
        (blob) => tab.postMessage({ type: "ragold:import", zip: blob }, origin),
        () => undefined,
      );
    } else if (data.ok) {
      finish();
      resolve(data.count);
    } else {
      finish(new RagoldTransferError("rejected", origin, data.error));
    }
  };

  const timeout = setTimeout(() => fail("timeout"), READY_TIMEOUT_MS);
  const poll = setInterval(() => {
    if (tab.closed) finish(new RagoldTransferError("closed", origin));
  }, CLOSED_POLL_MS);

  /** Stop listening, and reject with *error* if there is one. */
  function finish(error?: unknown) {
    window.removeEventListener("message", onMessage);
    clearTimeout(timeout);
    clearInterval(poll);

    if (error !== undefined) reject(error);
  }

  window.addEventListener("message", onMessage);
  void zip.catch((error: unknown) => {
    tab.close();
    finish(error);
  });

  return promise;
}
