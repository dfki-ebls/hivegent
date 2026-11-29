import { useQuery } from "@tanstack/react-query";
import { Trash2Icon, TriangleAlertIcon } from "lucide-react";
import { useTranslation } from "react-i18next";

import { TooltipButton } from "@/components/common/tooltip-button";
import { FieldError } from "@/components/ui/field";
import { ragoldQueries } from "@/api/ragold";
import {
  documentLocator,
  PASSAGE_GRADES,
  type PassageGrade,
  type RagoldDraftPassage,
  type RagoldReference,
} from "@/lib/ragold";
import { chunkPositionLabel } from "@/lib/chunks";
import { cn } from "@/lib/utils";
import {
  ChoiceToggle,
  DocumentIcon,
  T_OPTIONS,
  useChoiceOptions,
  useShippedName,
} from "@/components/chat/ragold/shared";

const GRADE_BORDERS: Record<PassageGrade, string> = {
  needed: "border-l-emerald-500",
  helpful: "border-l-sky-500",
  irrelevant: "border-l-muted-foreground/40",
  misleading: "border-l-destructive",
};

/**
 * A passage colored by its grade, with its document, its location, and its clamped text,
 * warned about when its workspace document no longer contains it, as text cited before an edit.
 */
export function PassageCard({
  document,
  passage,
  error,
  onGrade,
  onRemove,
}: {
  document: RagoldReference;
  passage: RagoldDraftPassage;
  error?: string;
  onGrade: (grade: PassageGrade) => void;
  onRemove: () => void;
}) {
  const { t } = useTranslation(undefined, T_OPTIONS);
  const grades = useChoiceOptions(PASSAGE_GRADES, ($) => $.grades);
  const name = useShippedName(document);
  const { location } = passage;
  const { data: stale } = useQuery({
    ...ragoldQueries.source(documentLocator(document)),
    select: (source) => !source.text.includes(passage.text),
    enabled: document.kind === "file",
  });

  return (
    <div
      className={cn(
        "flex flex-col gap-2 rounded-xl border border-l-4 p-3",
        passage.grade ? GRADE_BORDERS[passage.grade] : "border-l-border",
      )}
    >
      <div className="flex flex-wrap items-center gap-x-3 gap-y-2">
        <div className="flex min-w-48 flex-1 items-center gap-2 text-sm">
          <DocumentIcon kind={document.kind} className="size-4 shrink-0 text-muted-foreground" />
          <span className="min-w-0 truncate font-medium" title={documentLocator(document)}>
            {name}
          </span>
          <span className="shrink-0 text-xs text-muted-foreground">
            {!location
              ? t(($) => $.noLocation)
              : chunkPositionLabel(
                  location.from === location.to
                    ? { type: "line", line: location.from }
                    : { type: "line_range", startLine: location.from, endLine: location.to },
                )}
          </span>
        </div>
        <ChoiceToggle
          label={t(($) => $.grade)}
          options={grades}
          value={passage.grade}
          onChange={onGrade}
        />
        <TooltipButton label={t(($) => $.removePassage)} destructive onClick={onRemove}>
          <Trash2Icon />
        </TooltipButton>
      </div>
      <blockquote className="line-clamp-4 border-l-2 pl-3 text-sm whitespace-pre-wrap text-muted-foreground">
        {passage.text}
      </blockquote>
      {stale && (
        <p className="flex items-start gap-2 text-sm text-amber-700 dark:text-amber-400">
          <TriangleAlertIcon className="mt-0.5 size-4 shrink-0" />
          {t(($) => $.stalePassage)}
        </p>
      )}
      {error && <FieldError>{error}</FieldError>}
    </div>
  );
}
