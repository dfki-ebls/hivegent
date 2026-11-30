import { BotIcon, CheckIcon, CircleAlertIcon, CircleSlashIcon } from "lucide-react";
import { useTranslation } from "react-i18next";
import { Badge } from "@/components/ui/badge";
import { Button } from "@/components/ui/button";
import type { TaskOutcome } from "@/lib/chat/tasks";
import { useDocumentCanvasStore } from "@/stores/document-canvas-store";

/** The icon of a task by how it ended, `null` while it runs. */
export function TaskIcon({ outcome }: { outcome: TaskOutcome | null }) {
  if (outcome === null) return <BotIcon />;
  if (outcome === "ok") return <CheckIcon />;
  if (outcome === "cancelled") return <CircleSlashIcon />;

  return <CircleAlertIcon />;
}

/** An identifier of a task, such as the subagent it runs on as the tag of its line. */
export function TaskTag({ name }: { name: string }) {
  return (
    <Badge variant="secondary" className="font-mono">
      {name}
    </Badge>
  );
}

/** Opens the Tasks tab of the canvas, where every task shows with its subagent's run. */
export function ShowTasksButton() {
  const { t } = useTranslation();
  const setActiveTab = useDocumentCanvasStore((state) => state.setActiveTab);

  return (
    <Button
      variant="outline"
      size="sm"
      className="self-start"
      onClick={() => setActiveTab("tasks")}
    >
      <BotIcon data-icon="inline-start" />
      {t(($) => $.chat.tools.subagent.showTasks)}
    </Button>
  );
}
