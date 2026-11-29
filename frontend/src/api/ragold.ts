import { queryOptions } from "@tanstack/react-query";
import { z } from "zod";

import { encodeFilePath, jsonRequest, requestBlob, requestJson } from "@/api/client";
import { conversationUrl } from "@/api/conversations";
import { apiUrl } from "@/lib/health";
import {
  RagoldCitedPassageSchema,
  type RagoldExcerpt,
  type RagoldRequest,
  RagoldSourceSchema,
} from "@/lib/ragold";

/** Build the RAGold archive of one reply: its gold entry and the original documents. */
export function exportRagold(conversationId: string, request: RagoldRequest): Promise<Blob> {
  return requestBlob(
    conversationUrl(conversationId, "/ragold"),
    "exportRagold",
    jsonRequest("POST", request),
  );
}

export const ragoldQueries = {
  /** The plain text and shipped name of the workspace document *path*. */
  source: (path: string) =>
    queryOptions({
      queryKey: ["workspace", "ragold", path],
      queryFn: () =>
        requestJson(
          apiUrl(`/ragold/documents/${encodeFilePath(path)}`),
          "fetchRagoldSource",
          RagoldSourceSchema,
        ),
      // Workspace changes invalidate it, so reopening the picker or refocusing reuses it.
      staleTime: Infinity,
    }),
  /** The passages of the *excerpts* a reply cites from the workspace document *path*. */
  passages: (path: string, excerpts: readonly RagoldExcerpt[]) =>
    queryOptions({
      queryKey: ["workspace", "ragold", path, "passages", excerpts],
      queryFn: () =>
        requestJson(
          apiUrl(`/ragold/passages/${encodeFilePath(path)}`),
          "fetchRagoldSource",
          z.array(RagoldCitedPassageSchema),
          jsonRequest("POST", excerpts),
        ),
      staleTime: Infinity,
    }),
};
