import { useTranslation } from "react-i18next";
import { MarkdownText } from "@/components/chat/markdown/markdown-text";
import { TaskTag, ShowTasksButton, TaskIcon } from "@/components/chat/tasks/task-common";
import { TraceStepCollapsible } from "@/components/chat/trace-step";
import { Trace } from "@/components/ui/trace";
import type { TaskReport } from "@/lib/chat/tasks";

/**
 * Where a subagent's report reached the agent, which opens to what it said,
 * so a reply the report started shows what it answers.
 */
export function TaskReportPart({ report }: { report: TaskReport }) {
  const { t } = useTranslation();

  return (
    <Trace>
      <TraceStepCollapsible
        icon={<TaskIcon outcome={report.outcome} />}
        tag={<TaskTag name={report.agent_name} />}
        title={t(($) => $.chat.taskReport)}
        description={report.outcome !== "ok" && t(($) => $.documents.tasks.status[report.outcome])}
        contentClassName="flex flex-col gap-3"
      >
        <MarkdownText>{report.content}</MarkdownText>
        <ShowTasksButton />
      </TraceStepCollapsible>
    </Trace>
  );
}
