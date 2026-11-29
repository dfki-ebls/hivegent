import { useMutation, useQueries } from "@tanstack/react-query";
import { SendIcon } from "lucide-react";
import { useState } from "react";
import { useTranslation } from "react-i18next";

import { type Option, OptionSelect } from "@/components/option-select";
import { DialogBody, ScrollDialogContent } from "@/components/scroll-dialog-content";
import { LoadingPanel } from "@/components/common/status-panel";
import { Spinner } from "@/components/common/spinner";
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
  Field,
  FieldDescription,
  FieldError,
  FieldGroup,
  FieldLabel,
  FieldLegend,
  FieldSet,
} from "@/components/ui/field";
import { ItemGroup } from "@/components/ui/item";
import { Textarea } from "@/components/ui/textarea";
import { toast } from "@/components/ui/toast";
import { useChatContext, useConversationId } from "@/components/chat/chat-context";
import { i18n } from "@/i18n";
import { exportRagold, ragoldQueries } from "@/api/ragold";
import { useServerSettings } from "@/api/settings";
import { useWorkspaces } from "@/hooks/use-workspaces";
import { errorMessage } from "@/lib/utils";
import { joinTextParts, precedingUserText } from "@/lib/chat/chat-utils";
import type { ChatMessage } from "@/lib/chat/message";
import {
  ANSWERABILITIES,
  checkDraft,
  citedSources,
  documentLocator,
  draftFromReply,
  QUESTION_TYPES,
  type RagoldCitedPassage,
  type RagoldDraft,
  type RagoldRequest,
  RagoldTransferError,
  ragoldImportUrl,
  sameDocument,
  sendToRagold,
  withDocument,
  withPassage,
} from "@/lib/ragold";
import { useFetchedDocumentsStore } from "@/stores/fetched-documents-store";
import { T_OPTIONS, ChoiceToggle, useChoiceOptions } from "@/components/chat/ragold/shared";
import { DocumentPicker } from "@/components/chat/ragold/document-picker";
import { DocumentItem } from "@/components/chat/ragold/document-item";
import { KeyFactsField } from "@/components/chat/ragold/key-facts-field";
import { PassageCard } from "@/components/chat/ragold/passage-card";

function transferErrorMessage(error: unknown): string {
  if (!(error instanceof RagoldTransferError)) return errorMessage(error);

  return i18n.t(($) => $.chat.ragold[error.reason], {
    origin: error.origin,
    detail: error.detail,
  });
}

/** The description of the chosen option, such as an example question, nothing until one is chosen. */
function ChosenDescription<T extends string>({
  options,
  value,
  className,
}: {
  options: readonly Option<T>[];
  value: T | null;
  className?: string;
}) {
  const description = options.find((option) => option.value === value)?.description;

  return description ? (
    <FieldDescription className={className}>{description}</FieldDescription>
  ) : null;
}

interface RagoldFormProps {
  initial: RagoldDraft;
  messageId: string;
  pending: boolean;
  onTransfer: (request: RagoldRequest) => void;
}

/** The entry of one reply, whose field errors show once a transfer is tried. */
function RagoldForm({ initial, messageId, pending, onTransfer }: RagoldFormProps) {
  const { t } = useTranslation(undefined, T_OPTIONS);
  const questionTypes = useChoiceOptions(QUESTION_TYPES, ($) => $.questionTypes);
  const answerabilities = useChoiceOptions(ANSWERABILITIES, ($) => $.answerabilities);
  const [draft, setDraft] = useState(initial);
  const [tried, setTried] = useState(false);
  const { request, issues } = checkDraft(draft, messageId);
  const errorOf = (path: string) => {
    const issue = issues.get(path);

    if (issue === "staleKeyFact") return t(($) => $.staleKeyFact);

    if (!issue || !tried) return undefined;

    return issue === "gradeMissing" ? t(($) => $.gradeMissing) : t(($) => $.required);
  };
  const update = (changes: Partial<RagoldDraft>) => setDraft((prev) => ({ ...prev, ...changes }));

  const transfer = () => {
    setTried(true);

    if (request) onTransfer(request);
  };

  return (
    <>
      <DialogHeader>
        <DialogTitle>{t(($) => $.action)}</DialogTitle>
        <DialogDescription>{t(($) => $.description)}</DialogDescription>
      </DialogHeader>
      <DialogBody>
        <FieldGroup>
          <Field data-invalid={!!errorOf("query")}>
            <FieldLabel htmlFor="ragold-query">{t(($) => $.query)}</FieldLabel>
            <FieldDescription>{t(($) => $.queryDescription)}</FieldDescription>
            <Textarea
              id="ragold-query"
              aria-invalid={!!errorOf("query")}
              value={draft.query}
              onChange={(event) => update({ query: event.target.value })}
            />
            <FieldError>{errorOf("query")}</FieldError>
          </Field>
          <Field data-invalid={!!errorOf("questionType")}>
            <FieldLabel htmlFor="ragold-question-type">{t(($) => $.questionType)}</FieldLabel>
            <FieldDescription>{t(($) => $.questionTypeDescription)}</FieldDescription>
            <OptionSelect
              id="ragold-question-type"
              value={draft.questionType}
              options={questionTypes}
              placeholder={t(($) => $.choose)}
              onChange={(questionType) => update({ questionType })}
            />
            <ChosenDescription
              className="italic"
              options={questionTypes}
              value={draft.questionType}
            />
            <FieldError>{errorOf("questionType")}</FieldError>
          </Field>
          <Field data-invalid={!!errorOf("answerability")}>
            <FieldLabel>{t(($) => $.answerability)}</FieldLabel>
            <ChoiceToggle
              label={t(($) => $.answerability)}
              options={answerabilities}
              value={draft.answerability}
              onChange={(answerability) => update({ answerability })}
            />
            <ChosenDescription options={answerabilities} value={draft.answerability} />
            <FieldError>{errorOf("answerability")}</FieldError>
          </Field>
          <FieldSet>
            <FieldLegend variant="label">{t(($) => $.passages)}</FieldLegend>
            <FieldDescription>{t(($) => $.passagesDescription)}</FieldDescription>
            <DocumentPicker
              onPick={(path) => setDraft((prev) => withDocument(prev, { kind: "file", path }))}
            />
            {draft.documents.length === 0 ? (
              <p className="text-sm text-muted-foreground">{t(($) => $.noDocuments)}</p>
            ) : (
              <ItemGroup>
                {draft.documents.map((document) => (
                  <DocumentItem
                    key={`${document.kind}:${documentLocator(document)}`}
                    document={document}
                    onAdd={(passage) => setDraft((prev) => withPassage(prev, document, passage))}
                    onRemove={() =>
                      setDraft((prev) => ({
                        ...prev,
                        documents: prev.documents.filter((item) => !sameDocument(item, document)),
                      }))
                    }
                  />
                ))}
              </ItemGroup>
            )}
            {draft.documents.every(({ passages }) => passages.length === 0) && (
              <p className="text-sm text-muted-foreground">{t(($) => $.noPassages)}</p>
            )}
            {draft.documents.flatMap((document, documentIndex) =>
              document.passages.map((passage, index) => (
                <PassageCard
                  // Passages of one text differ in their location.
                  key={[
                    document.kind,
                    documentLocator(document),
                    passage.text,
                    passage.location?.from,
                    passage.location?.to,
                  ].join("\n")}
                  document={document}
                  passage={passage}
                  error={errorOf(`documents.${documentIndex}.passages.${index}.grade`)}
                  onGrade={(grade) =>
                    setDraft((prev) => withPassage(prev, document, { ...passage, grade }))
                  }
                  onRemove={() =>
                    setDraft((prev) => ({
                      ...prev,
                      documents: prev.documents.map((item) =>
                        sameDocument(item, document)
                          ? {
                              ...item,
                              passages: item.passages.filter((other) => other !== passage),
                            }
                          : item,
                      ),
                    }))
                  }
                />
              )),
            )}
          </FieldSet>
          <KeyFactsField draft={draft} setDraft={setDraft} errorOf={errorOf} />
          <Field>
            <FieldLabel htmlFor="ragold-notes">{t(($) => $.notes)}</FieldLabel>
            <FieldDescription>{t(($) => $.notesDescription)}</FieldDescription>
            <Textarea
              id="ragold-notes"
              value={draft.notes}
              onChange={(event) => update({ notes: event.target.value })}
            />
          </Field>
        </FieldGroup>
      </DialogBody>
      <DialogFooter>
        <DialogClose disabled={pending} render={<Button variant="outline" />}>
          {i18n.t(($) => $.common.actions.cancel)}
        </DialogClose>
        <Button disabled={pending} onClick={transfer}>
          {pending ? <Spinner data-icon="inline-start" /> : <SendIcon data-icon="inline-start" />}
          {t(($) => $.transfer)}
        </Button>
      </DialogFooter>
    </>
  );
}

/**
 * The form of the reply *messageId*, once the passages of the documents it cites
 * loaded, the captured text as the picker shows it.
 */
function PrefilledForm({ reply, ...props }: Omit<RagoldFormProps, "initial"> & { reply: string }) {
  const { chat } = useChatContext();
  const workspaces = useWorkspaces();
  const [cited] = useState(() => {
    const { documents, chunks } = useFetchedDocumentsStore.getState();

    return citedSources(reply, documents, chunks, workspaces);
  });
  const cut = useQueries({
    queries: [...cited.excerpts].map(([path, excerpts]) => ragoldQueries.passages(path, excerpts)),
    combine: (results) => ({
      pending: results.some((result) => result.isPending),
      byPath: new Map(
        [...cited.excerpts.keys()].flatMap((path, index): [string, RagoldCitedPassage[]][] => {
          const data = results[index]?.data;

          return data ? [[path, data]] : [];
        }),
      ),
    }),
  });

  if (cut.pending) return <LoadingPanel />;

  const query = precedingUserText(chat.messages, props.messageId);

  return (
    <RagoldForm initial={draftFromReply(query, reply, cut.byPath, cited.snippets)} {...props} />
  );
}

/** The transfer of one reply, which runs to its end once started, keeping its dialog open. */
function RagoldTransfer({
  messageId,
  reply,
  ragoldUrl,
  conversationId,
}: {
  messageId: string;
  reply: string;
  ragoldUrl: string;
  conversationId: string;
}) {
  const { t } = useTranslation(undefined, T_OPTIONS);
  const [open, setOpen] = useState(false);
  const target = ragoldImportUrl(ragoldUrl);
  const send = useMutation({
    mutationFn: ({ tab, request }: { tab: Window; request: RagoldRequest }) =>
      sendToRagold(tab, target.origin, exportRagold(conversationId, request)),
    onSuccess: (count) => {
      toast.add({ type: "success", title: t(($) => $.done, { count }) });
      setOpen(false);
    },
    onError: (error) => toast.add({ type: "error", title: transferErrorMessage(error) }),
  });

  // Opened in the click itself, so popup blockers let it through.
  const transfer = (request: RagoldRequest) => {
    if (send.isPending) return;

    const tab = window.open(target);

    if (!tab) {
      toast.add({ type: "error", title: t(($) => $.popupBlocked) });
      return;
    }

    send.mutate({ tab, request });
  };

  return (
    <>
      <TooltipButton label={t(($) => $.action)} onClick={() => setOpen(true)}>
        <SendIcon />
      </TooltipButton>
      <Dialog open={open} onOpenChange={(next) => (next || !send.isPending) && setOpen(next)}>
        <ScrollDialogContent className="sm:max-w-3xl">
          <PrefilledForm
            messageId={messageId}
            reply={reply}
            pending={send.isPending}
            onTransfer={transfer}
          />
        </ScrollDialogContent>
      </Dialog>
    </>
  );
}

/**
 * The action that hands a reply to RAGold as a gold benchmark entry, shown only
 * when the deployment names a RAGold and the conversation is persisted.
 */
export function RagoldAction({ message }: { message: ChatMessage }) {
  const ragoldUrl = useServerSettings((settings) => settings.ragold_url);
  const conversationId = useConversationId();

  if (!ragoldUrl || !conversationId) return null;

  return (
    <RagoldTransfer
      messageId={message.id}
      reply={joinTextParts(message.parts) ?? ""}
      ragoldUrl={ragoldUrl}
      conversationId={conversationId}
    />
  );
}
