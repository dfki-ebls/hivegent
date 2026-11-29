import { afterEach, describe, expect, it, vi } from "vitest";

import {
  ANSWERABILITIES,
  checkDraft,
  citedSources,
  draftFromReply,
  KEY_FACT_IMPORTANCES,
  PASSAGE_GRADES,
  QUESTION_TYPES,
  type RagoldDraft,
  type RagoldSource,
  RagoldTransferError,
  selectedPassage,
  sendToRagold,
  withKeyFact,
  withPassage,
} from "@/lib/ragold";
import { useFetchedDocumentsStore } from "@/stores/fetched-documents-store";
// Vendored from RAGold, which the backend validates its archives against.
import ragoldSchema from "../../../../schemas/ragold.json";

const { Annotation, KeyFact, Passage } = ragoldSchema.$defs;

/** `# Title\n\nBees **fly**.\nBees sting.` rendered as plain text. */
const SOURCE: RagoldSource = {
  name: "report.md",
  text: "Title\nBees fly. Bees sting.",
  lines: [
    [1, 1],
    [3, 4],
  ],
  fileLines: [
    [1, 1],
    [3, 4],
  ],
};

const DRAFT: RagoldDraft = {
  query: " Q? ",
  response: " Bees fly. ",
  questionType: "simple",
  answerability: "answerable",
  notes: " ",
  keyFacts: [{ text: "fly", importance: "must" }],
  documents: [
    { kind: "file", path: "~/a.md", passages: [{ text: "Bees fly.", grade: "needed" }] },
    { kind: "web", url: "https://bees.test/hive", name: "bees.test/hive", passages: [] },
  ],
};

it("prefills the cut passages of the captured lines and the cited web snippets the captured outputs support", () => {
  const store = useFetchedDocumentsStore.getState();
  store.clearAll();
  store.markFullDocument("~/report.md", "# Title\n\nBees **fly**.\nBees sting.", "read");
  store.markFullDocument("https://bees.test/a", "# Bees\nBees buzz.", "web");
  store.addChunk({
    filename: "https://bees.test/b",
    content: " Bees dance. ",
    origin: "web",
    position: { type: "web_result", url: "https://bees.test/b" },
  });
  const { documents, chunks } = useFetchedDocumentsStore.getState();
  const reply =
    'Bees fly <cite src="~/report.md" line="3" />. Unread <cite src="~/other.md" line="1"/>, again <cite src="~/report.md" line="4"/>. ' +
    'Bees buzz <cite src="https://bees.test/a" line="2"/> and dance <cite src="https://bees.test/b"/>.';

  const location = { type: "line", from: 3, to: 4 } as const;

  const cited = citedSources(reply, documents, chunks, [{ scope: "~" }]);
  const draft = draftFromReply(
    " Bees? ",
    reply,
    new Map([["~/report.md", [{ text: "Bees fly. Bees sting.", location }]]]),
    cited.snippets,
  );

  expect(cited.excerpts).toEqual(
    new Map([
      [
        "~/report.md",
        [
          { from: 3, text: "Bees **fly**." },
          { from: 4, text: "Bees sting." },
        ],
      ],
    ]),
  );
  expect(draft.query).toBe("Bees?");
  expect(draft.response).toBe("Bees fly. Unread, again. Bees buzz and dance.");
  expect(draft.documents).toEqual([
    {
      kind: "file",
      path: "~/report.md",
      passages: [{ text: "Bees fly. Bees sting.", grade: null, location }],
    },
    {
      kind: "web",
      url: "https://bees.test/a",
      name: "bees.test/a",
      passages: [{ text: "Bees buzz.", grade: null }],
    },
    {
      kind: "web",
      url: "https://bees.test/b",
      name: "bees.test/b",
      passages: [{ text: "Bees dance.", grade: null }],
    },
  ]);
});

it("locates a selection by the file lines of the plain lines it spans", () => {
  expect(selectedPassage(SOURCE, 0, 10)).toEqual({
    text: "Title\nBees",
    grade: null,
    location: { type: "line", from: 1, to: 4 },
  });
});

describe("checkDraft", () => {
  it("trims the request and omits blank notes", () => {
    expect(checkDraft(DRAFT, "m1").request).toEqual({
      ...DRAFT,
      query: "Q?",
      response: "Bees fly.",
      notes: undefined,
      messageId: "m1",
    });
  });

  it("accepts web documents of any HTTP(S) host and rejects other schemes", () => {
    const issues = (url: string) =>
      checkDraft({ ...DRAFT, documents: [{ kind: "web", url, name: "Bees", passages: [] }] }, "m1")
        .issues;

    expect(issues("http://localhost:8080/x").size).toBe(0);
    expect(issues("http://10.0.0.1/").size).toBe(0);
    expect(issues("ftp://x").get("documents.0.url")).toBe("required");
  });

  it("names the missing fields and stale key facts", () => {
    const { request, issues } = checkDraft(
      {
        ...DRAFT,
        query: " ",
        questionType: null,
        documents: [
          { kind: "file", path: "~/a.md", passages: [{ text: "Bees fly.", grade: null }] },
          {
            kind: "web",
            url: "https://bees.test",
            name: "bees.test",
            passages: [
              { text: "Bees", grade: "needed", location: { type: "line", from: 1, to: 1 } },
            ],
          },
        ],
        keyFacts: [{ text: "swim", importance: "nice" }],
      },
      "m1",
    );

    expect(request).toBeNull();
    expect(Object.fromEntries(issues)).toEqual({
      query: "required",
      questionType: "required",
      "documents.0.passages.0.grade": "gradeMissing",
      "documents.1.passages.0": "required",
      "keyFacts.0.text": "staleKeyFact",
    });
  });
});

it("regrades and locates a repeated passage and replaces a repeated key fact", () => {
  const location = { type: "line", from: 1, to: 1 } as const;
  const draft = withKeyFact(
    withPassage(
      DRAFT,
      { kind: "file", path: "~/a.md" },
      { text: "Bees fly.", grade: "helpful", location },
    ),
    { text: "fly", importance: "nice" },
  );

  expect(draft.documents[0]?.passages).toEqual([{ text: "Bees fly.", grade: "helpful", location }]);
  expect(draft.keyFacts).toEqual([{ text: "fly", importance: "nice" }]);
});

describe("sendToRagold", () => {
  afterEach(() => vi.useRealTimers());

  it("refuses a RAGold that does not read format version 4 and closes its tab", async () => {
    vi.useFakeTimers();
    const tab = { closed: false, close: vi.fn<() => void>(), postMessage: vi.fn<() => void>() };
    const sent = sendToRagold(
      tab as unknown as Window,
      "https://ragold.test",
      new Promise(() => {}),
    );
    const event = new MessageEvent("message", {
      data: { type: "ragold:ready", versions: [3] },
      origin: "https://ragold.test",
    });
    Object.defineProperty(event, "source", { value: tab });
    window.dispatchEvent(event);

    await expect(sent).rejects.toEqual(
      new RagoldTransferError("incompatible", "https://ragold.test"),
    );
    expect(tab.close).toHaveBeenCalled();
    expect(tab.postMessage).not.toHaveBeenCalled();
  });
});

it("offers the question types, answerabilities, grades and importances RAGold accepts", () => {
  expect(Annotation.properties.questionType.enum).toEqual(QUESTION_TYPES);
  expect(Annotation.properties.answerability.enum).toEqual(ANSWERABILITIES);
  expect(Passage.properties.grade.enum).toEqual(PASSAGE_GRADES);
  expect(KeyFact.properties.importance.enum).toEqual(KEY_FACT_IMPORTANCES);
});
