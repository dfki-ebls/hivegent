import { MarkdownText } from "@/components/chat/markdown/markdown-text";
import { ShowTasksButton, TaskTag } from "@/components/chat/tasks/task-common";
import { ToolCard } from "@/components/chat/tools/tool-card";
import { type ToolRenderProps, toolInput } from "@/lib/chat/tool-part";

/**
 * The task handed to the subagent, under badges for the other arguments it was given,
 * those of the `delegate_task` tool of pydantic-ai-harness, such as the model.
 */
function SubagentTask({
  input: { task, agent_name: _agent, ...args },
}: {
  input: Record<string, unknown>;
}) {
  const values = Object.values(args).filter((value) => typeof value === "string");

  return (
    <>
      {values.length > 0 && (
        <div className="flex flex-wrap gap-1.5">
          {values.map((value) => (
            <TaskTag key={value} name={value} />
          ))}
        </div>
      )}
      {typeof task === "string" && task && <p>{task}</p>}
    </>
  );
}

/**
 * A delegation as a line tagged with its subagent that stays closed until the user opens it
 * to the task it handed over and its result: the report of a task the agent waited for,
 * or the receipt of one in the background, which runs past the turn.
 * Either run shows in the Tasks tab of the canvas.
 */
export function DelegateTool({ part, prompt }: ToolRenderProps) {
  const input = toolInput(part);
  const agent = input?.agent_name;

  return (
    <ToolCard
      toolName="delegate_task"
      part={part}
      prompt={prompt}
      tag={typeof agent === "string" && agent && <TaskTag name={agent} />}
      parameters={input && <SubagentTask input={input} />}
    >
      {typeof part.output === "string" && <MarkdownText>{part.output}</MarkdownText>}
      <ShowTasksButton />
    </ToolCard>
  );
}
