import { useQuery } from "@tanstack/react-query";
import { PlusIcon, Trash2Icon } from "lucide-react";
import { useRef, useState } from "react";
import { useTranslation } from "react-i18next";

import { ErrorAlert } from "@/components/common/error-alert";
import { LoadingPanel } from "@/components/common/status-panel";
import { ScrollDialogContent } from "@/components/scroll-dialog-content";
import { TooltipButton } from "@/components/common/tooltip-button";
import { Button } from "@/components/ui/button";
import {
  Dialog,
  DialogClose,
  DialogDescription,
  DialogFooter,
  DialogHeader,
  DialogTitle,
} from "@/components/ui/dialog";
import {
  Item,
  ItemActions,
  ItemContent,
  ItemDescription,
  ItemMedia,
  ItemTitle,
} from "@/components/ui/item";
import { Textarea } from "@/components/ui/textarea";
import { ragoldQueries } from "@/api/ragold";
import {
  documentLocator,
  PASSAGE_GRADES,
  type RagoldDraftDocument,
  type RagoldDraftPassage,
  type RagoldReference,
  selectedPassage,
} from "@/lib/ragold";
import {
  AddButtons,
  DocumentIcon,
  GRADE_TONES,
  T_OPTIONS,
  useChoiceOptions,
  useShippedName,
  useTextSelection,
} from "@/components/chat/ragold/shared";

type AddPassage = (passage: RagoldDraftPassage) => void;

/**
 * Pick passages of the workspace *document* by selecting its plain text, one after another, and
 * add each with its grade, exactly as shown.
 */
function PassagePicker({
  document,
  passageCount,
  onAdd,
}: {
  document: Extract<RagoldReference, { kind: "file" }>;
  passageCount: number;
  onAdd: AddPassage;
}) {
  const { t } = useTranslation(undefined, T_OPTIONS);
  const grades = useChoiceOptions(PASSAGE_GRADES, ($) => $.grades);
  const name = useShippedName(document);
  const source = useQuery(ragoldQueries.source(document.path));
  const textarea = useRef<HTMLTextAreaElement>(null);
  const selection = useTextSelection(textarea);

  return (
    <>
      <DialogHeader>
        <DialogTitle>{t(($) => $.addPassages)}</DialogTitle>
        <DialogDescription>{t(($) => $.passageDescription, { document: name })}</DialogDescription>
      </DialogHeader>
      {source.isPending ? (
        <LoadingPanel />
      ) : source.isError ? (
        <ErrorAlert error={source.error} />
      ) : (
        <Textarea
          ref={textarea}
          readOnly
          aria-label={name}
          value={source.data.text}
          onSelect={selection.onSelect}
          className="min-h-0 flex-1 resize-none text-sm"
        />
      )}
      <DialogFooter className="flex-wrap">
        <p aria-live="polite" className="text-sm text-muted-foreground sm:mr-auto sm:self-center">
          {t(($) => $.passageCount, { count: passageCount })}
        </p>
        <AddButtons
          options={grades}
          tones={GRADE_TONES}
          disabled={!selection.text || !source.data}
          onAdd={(grade) => {
            if (!source.data) return;

            onAdd({ ...selectedPassage(source.data, selection.start, selection.end), grade });
            selection.clear();
          }}
        />
        <DialogClose render={<Button />}>{t(($) => $.close)}</DialogClose>
      </DialogFooter>
    </>
  );
}

/**
 * A shipped document by the name of its file, with actions to pick its passages or drop it,
 * or a web page, whose passages are the cited snippets only.
 */
export function DocumentItem({
  document,
  onAdd,
  onRemove,
}: {
  document: RagoldDraftDocument;
  onAdd: AddPassage;
  onRemove: () => void;
}) {
  const { t } = useTranslation(undefined, T_OPTIONS);
  const name = useShippedName(document);
  const [picking, setPicking] = useState(false);

  return (
    <Item variant="outline" size="sm">
      <ItemMedia variant="icon">
        <DocumentIcon kind={document.kind} />
      </ItemMedia>
      <ItemContent className="min-w-0">
        <ItemTitle>{name}</ItemTitle>
        <ItemDescription className="truncate">{documentLocator(document)}</ItemDescription>
      </ItemContent>
      <ItemActions>
        {document.kind === "file" && (
          <>
            <TooltipButton label={t(($) => $.addPassages)} onClick={() => setPicking(true)}>
              <PlusIcon />
            </TooltipButton>
            {/* Each document has its own picker, so a selection never carries over to another. */}
            <Dialog open={picking} onOpenChange={setPicking}>
              <ScrollDialogContent className="h-[80dvh] sm:max-w-3xl">
                <PassagePicker
                  document={document}
                  passageCount={document.passages.length}
                  onAdd={onAdd}
                />
              </ScrollDialogContent>
            </Dialog>
          </>
        )}
        <TooltipButton label={t(($) => $.removeDocument)} destructive onClick={onRemove}>
          <Trash2Icon />
        </TooltipButton>
      </ItemActions>
    </Item>
  );
}
