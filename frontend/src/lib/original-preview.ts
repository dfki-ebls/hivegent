import type { Sheet } from "read-excel-file/browser";

/** An original the browser renders through a parser rather than as plain media. */
export type DocumentKind = "pdf" | "docx" | "xlsx";

/** An image or video, which its text describes, so both show together. */
export type MediaPreview = { kind: "media"; path: string; mediaType?: string | null; alt: string };

/** A document, which its text converts, so the original shows in a tab of its own. */
export type ParsedPreview = { kind: DocumentKind; documentPath: string };

/** The original of a document as the dialog shows it. */
export type DocumentPreview = MediaPreview | ParsedPreview;

const DOCUMENT_KINDS: readonly DocumentKind[] = ["pdf", "docx", "xlsx"];

/** The parsed original per kind, as the Preview tab renders it. */
export interface OriginalContent {
  /** An object URL, which the query cache revokes with its entry. */
  pdf: string;
  docx: string;
  xlsx: Sheet[];
}

/**
 * The preview of a file by its media type or extension.
 * Keyed on the original, so an SVG indexed as text previews as an image.
 */
export function previewKind(
  mediaType: string | null | undefined,
  path: string | null | undefined,
): "media" | DocumentKind | null {
  if (mediaType?.startsWith("image/") || mediaType?.startsWith("video/")) return "media";
  if (mediaType === "application/pdf") return "pdf";

  const extension = path?.slice(path.lastIndexOf(".") + 1).toLowerCase() ?? "";

  return DOCUMENT_KINDS.find((kind) => kind === extension) ?? null;
}

/** What the worker parses each kind to, which the page finishes where it needs the DOM. */
export interface WorkerParsed {
  docx: string;
  xlsx: Sheet[];
}

export type WorkerRequest = {
  [K in keyof WorkerParsed]: { kind: K; blob: Blob };
}[keyof WorkerParsed];
export type WorkerReply<T> = { value: T } | { error: string };

/** *blob* parsed as *kind* by a worker of its own, which *signal* terminates. */
function parseInWorker<K extends keyof WorkerParsed>(
  kind: K,
  blob: Blob,
  signal?: AbortSignal,
): Promise<WorkerParsed[K]> {
  return new Promise((resolve, reject) => {
    signal?.throwIfAborted();
    const worker = new Worker(new URL("./original-worker.ts", import.meta.url), {
      type: "module",
    });
    const settle = (finish: () => void) => {
      worker.terminate();
      signal?.removeEventListener("abort", abort);
      finish();
    };
    const abort = () => settle(() => reject(signal?.reason));

    signal?.addEventListener("abort", abort, { once: true });
    worker.addEventListener("message", ({ data }: MessageEvent<WorkerReply<WorkerParsed[K]>>) =>
      settle(() => ("value" in data ? resolve(data.value) : reject(new Error(data.error)))),
    );
    worker.addEventListener("error", (event) => settle(() => reject(new Error(event.message))));
    worker.postMessage({ kind, blob });
  });
}

/** What mammoth emits, which is all the page keeps of a converted document. */
const DOCX_TAGS = [
  "p",
  "h1",
  "h2",
  "h3",
  "h4",
  "h5",
  "h6",
  "strong",
  "em",
  "u",
  "s",
  "sup",
  "sub",
  "br",
  "a",
  "ul",
  "ol",
  "li",
  "table",
  "thead",
  "tbody",
  "tr",
  "th",
  "td",
  "img",
];
const DOCX_ATTRIBUTES = ["href", "colspan", "rowspan", "src", "alt"];

/**
 * *html* as mammoth emits it, reduced to what it can emit, so no script, style, form, or id reaches the page.
 * Links leave in a new tab and may only be web or mail links, while images are embedded as data URIs.
 */
export async function sanitizeDocx(html: string): Promise<string> {
  const { default: DOMPurify } = await import("dompurify");
  const fragment = DOMPurify.sanitize(html, {
    ALLOWED_TAGS: DOCX_TAGS,
    ALLOWED_ATTR: DOCX_ATTRIBUTES,
    ALLOWED_URI_REGEXP: /^(?:https?|mailto):/i,
    ADD_URI_SAFE_ATTR: ["colspan", "rowspan"],
    ALLOW_DATA_ATTR: false,
    ALLOW_ARIA_ATTR: false,
    RETURN_DOM_FRAGMENT: true,
  });

  if (!fragment) throw new Error("Could not sanitize the document preview.");

  for (const link of fragment.querySelectorAll("a")) {
    link.target = "_blank";
    link.rel = "noopener noreferrer";
  }

  const container = document.createElement("div");
  container.append(fragment);

  return container.innerHTML;
}

/** The parsed original per kind, its library loaded on first use, away from the page where it can. */
export const parseOriginal: {
  [K in DocumentKind]: (blob: Blob, signal?: AbortSignal) => Promise<OriginalContent[K]>;
} = {
  // Retyped so the frame showing it never renders other content.
  pdf: async (blob) => URL.createObjectURL(new Blob([blob], { type: "application/pdf" })),
  docx: async (blob, signal) => sanitizeDocx(await parseInWorker("docx", blob, signal)),
  xlsx: (blob, signal) => parseInWorker("xlsx", blob, signal),
};
