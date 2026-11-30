import { useQuery } from "@tanstack/react-query";
import type { SelectorParam } from "i18next";
import { FileTextIcon, GlobeIcon, type LucideIcon, PlusIcon } from "lucide-react";
import { type RefObject, type SyntheticEvent, useState } from "react";
import { useTranslation } from "react-i18next";

import type { Option } from "@/components/option-select";
import { Button } from "@/components/ui/button";
import { ToggleGroup, ToggleGroupItem } from "@/components/ui/toggle-group";
import { ragoldQueries } from "@/api/ragold";
import { keyPrefix } from "@/i18n";
import { documentLocator, type PassageGrade, type RagoldReference } from "@/lib/ragold";
import { basename } from "@/lib/utils";

export const T_OPTIONS = keyPrefix(($) => $.chat.ragold);

/** Classes per option that set its `--tone` color. */
type Tones<T extends string> = Readonly<Record<T, string>>;

/** The colors of the passage grades, on cards and on the buttons that set them. */
export const GRADE_TONES: Tones<PassageGrade> = {
  needed: "[--tone:var(--color-emerald-500)]",
  helpful: "[--tone:var(--color-sky-500)]",
  misleading: "[--tone:var(--color-destructive)]",
};

/** Tinted in the `--tone` color, ringed once picked. */
const TONED =
  "border-(--tone)/60 bg-(--tone)/15 hover:bg-(--tone)/25 aria-pressed:bg-(--tone)/30 aria-pressed:inset-ring-2 aria-pressed:inset-ring-(--tone)";

function toneOf<T extends string>(tones: Tones<T> | undefined, value: T) {
  return tones && `${TONED} ${tones[value]}`;
}

type Catalog = Parameters<SelectorParam<"translation", (typeof T_OPTIONS)["keyPrefix"]>>[0];

/** The choices *values* of an entry with RAGold's labels and descriptions, which *group* selects. */
export function useChoiceOptions<T extends string>(
  values: readonly T[],
  group: ($: Catalog) => Readonly<Record<T, { label: string; description: string }>>,
): Option<T>[] {
  const { t } = useTranslation(undefined, T_OPTIONS);

  return values.map((value) => ({
    value,
    label: t(($) => group($)[value].label),
    description: t(($) => group($)[value].description),
  }));
}

/**
 * The name the archive ships *document* as: its file's, its base name
 * until known, or for a web page its given name.
 */
export function useShippedName(document: RagoldReference): string {
  const { data } = useQuery({
    ...ragoldQueries.source(documentLocator(document)),
    select: (source) => source.name,
    enabled: document.kind === "file",
  });

  if (document.kind === "web") return document.name;

  return data ?? basename(document.path);
}

const DOCUMENT_ICONS: Record<RagoldReference["kind"], LucideIcon> = {
  file: FileTextIcon,
  web: GlobeIcon,
};

/** The icon of a workspace document or a web page. */
export function DocumentIcon({
  kind,
  className,
}: {
  kind: RagoldReference["kind"];
  className?: string;
}) {
  const Icon = DOCUMENT_ICONS[kind];

  return <Icon className={className} />;
}

/** A text selection, trimmed, with its offsets in the selected value. */
interface Selection {
  text: string;
  start: number;
  end: number;
}

const NO_SELECTION: Selection = { text: "", start: 0, end: 0 };

/** The trimmed text selected in *ref*, and a way to collapse the selection once it is used. */
export function useTextSelection(ref: RefObject<HTMLTextAreaElement | null>) {
  const [selection, setSelection] = useState(NO_SELECTION);

  const onSelect = ({
    currentTarget: { value, selectionStart, selectionEnd },
  }: SyntheticEvent<HTMLTextAreaElement>) => {
    const raw = value.slice(selectionStart, selectionEnd);
    const start = selectionStart + raw.length - raw.trimStart().length;
    const text = raw.trim();

    setSelection({ text, start, end: start + text.length });
  };

  const clear = () => {
    setSelection(NO_SELECTION);
    ref.current?.setSelectionRange(ref.current.selectionEnd, ref.current.selectionEnd);
  };

  return { ...selection, onSelect, clear };
}

/** One button per option that adds the selected text with that option, so each pick is explicit. */
export function AddButtons<T extends string>({
  options,
  disabled,
  onAdd,
  tones,
}: {
  options: readonly Option<T>[];
  disabled: boolean;
  onAdd: (value: T) => void;
  tones?: Tones<T>;
}) {
  return options.map((option) => (
    <Button
      key={option.value}
      variant={tones ? "secondary" : "outline"}
      className={toneOf(tones, option.value)}
      title={option.description}
      disabled={disabled}
      onClick={() => onAdd(option.value)}
    >
      <PlusIcon data-icon="inline-start" />
      {option.label}
    </Button>
  ));
}

/** A single choice among a few options, their descriptions as tooltips, unset until picked. */
export function ChoiceToggle<T extends string>({
  options,
  value,
  label,
  onChange,
  tones,
}: {
  options: readonly Option<T>[];
  value: T | null;
  label: string;
  onChange: (value: T) => void;
  tones?: Tones<T>;
}) {
  return (
    <ToggleGroup
      aria-label={label}
      variant="outline"
      size="sm"
      spacing={0}
      className="flex-wrap"
      value={value ? [value] : []}
      onValueChange={([next]) => {
        const option = options.find((item) => item.value === next);

        if (option) onChange(option.value);
      }}
    >
      {options.map((option) => (
        <ToggleGroupItem
          key={option.value}
          value={option.value}
          title={option.description}
          className={toneOf(tones, option.value)}
        >
          {option.label}
        </ToggleGroupItem>
      ))}
    </ToggleGroup>
  );
}
