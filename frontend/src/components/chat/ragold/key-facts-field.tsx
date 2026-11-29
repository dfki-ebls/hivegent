import { Trash2Icon } from "lucide-react";
import { useRef } from "react";
import { useTranslation } from "react-i18next";

import { TooltipButton } from "@/components/common/tooltip-button";
import {
  Field,
  FieldDescription,
  FieldError,
  FieldLabel,
  FieldLegend,
  FieldSet,
} from "@/components/ui/field";
import { Textarea } from "@/components/ui/textarea";
import { KEY_FACT_IMPORTANCES, type RagoldDraft, withKeyFact } from "@/lib/ragold";
import {
  AddButtons,
  ChoiceToggle,
  T_OPTIONS,
  useChoiceOptions,
  useTextSelection,
} from "@/components/chat/ragold/shared";

/** The ideal answer and its key facts, marked by selecting its text, each with its importance. */
export function KeyFactsField({
  draft,
  setDraft,
  errorOf,
}: {
  draft: RagoldDraft;
  setDraft: (update: (prev: RagoldDraft) => RagoldDraft) => void;
  /** The error of the field at a dotted path, such as `keyFacts.0.text`. */
  errorOf: (path: string) => string | undefined;
}) {
  const { t } = useTranslation(undefined, T_OPTIONS);
  const importances = useChoiceOptions(KEY_FACT_IMPORTANCES, ($) => $.importances);
  const textarea = useRef<HTMLTextAreaElement>(null);
  const selection = useTextSelection(textarea);
  const responseError = errorOf("response");

  return (
    <>
      <Field data-invalid={!!responseError}>
        <FieldLabel htmlFor="ragold-response">{t(($) => $.response)}</FieldLabel>
        <FieldDescription>{t(($) => $.responseDescription)}</FieldDescription>
        <Textarea
          ref={textarea}
          id="ragold-response"
          aria-invalid={!!responseError}
          value={draft.response}
          onChange={(event) => setDraft((prev) => ({ ...prev, response: event.target.value }))}
          onSelect={selection.onSelect}
          className="max-h-64"
        />
        <FieldError>{responseError}</FieldError>
      </Field>
      <FieldSet>
        <FieldLegend variant="label">{t(($) => $.keyFacts)}</FieldLegend>
        <FieldDescription>{t(($) => $.keyFactsDescription)}</FieldDescription>
        <div className="flex flex-wrap gap-2">
          <AddButtons
            options={importances}
            disabled={!selection.text}
            onAdd={(importance) => {
              setDraft((prev) => withKeyFact(prev, { text: selection.text, importance }));
              selection.clear();
            }}
          />
        </div>
        {draft.keyFacts.length === 0 && (
          <p className="text-sm text-muted-foreground">{t(($) => $.noKeyFacts)}</p>
        )}
        {draft.keyFacts.map((fact, index) => (
          <div key={fact.text} className="flex flex-wrap items-start gap-2">
            <div className="min-w-48 flex-1">
              <p className="line-clamp-4 text-sm whitespace-pre-wrap">{fact.text}</p>
              <FieldError>{errorOf(`keyFacts.${index}.text`)}</FieldError>
            </div>
            <ChoiceToggle
              label={t(($) => $.importance)}
              options={importances}
              value={fact.importance}
              onChange={(importance) =>
                setDraft((prev) => withKeyFact(prev, { ...fact, importance }))
              }
            />
            <TooltipButton
              label={t(($) => $.removeKeyFact)}
              destructive
              onClick={() =>
                setDraft((prev) => ({
                  ...prev,
                  keyFacts: prev.keyFacts.filter((item) => item.text !== fact.text),
                }))
              }
            >
              <Trash2Icon />
            </TooltipButton>
          </div>
        ))}
      </FieldSet>
    </>
  );
}
