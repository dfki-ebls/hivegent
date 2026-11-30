import { useMutation, useQuery, useQueryClient } from "@tanstack/react-query";
import { BotIcon, SquareIcon } from "lucide-react";
import { useEffect } from "react";
import { useTranslation } from "react-i18next";

import { type DelegatedTask, syncTaskQueries, taskMutations, taskQueries } from "@/api/tasks";
import { keyPrefix } from "@/i18n";
import { MessageLiveProvider, useConversationId } from "@/components/chat/chat-context";
import { ProcessingTrace, ReplyBlocks } from "@/components/chat/chain-of-thought";
import { MarkdownText } from "@/components/chat/markdown/markdown-text";
import { MessagePart } from "@/components/chat/message-part";
import { UserBubble } from "@/components/chat/parts/user-text-part";
import { TaskTag, TaskIcon } from "@/components/chat/tasks/task-common";
import { TraceStepCollapsible } from "@/components/chat/trace-step";
import { StatusPanel } from "@/components/common/status-panel";
import { TooltipButton } from "@/components/common/tooltip-button";
import { Message, MessageContent } from "@/components/ui/message";
import { ScrollArea } from "@/components/ui/scroll-area";
import { Trace } from "@/components/ui/trace";
import { isProcessing, joinTextParts } from "@/lib/chat/chat-utils";
import type { ChatMessage } from "@/lib/chat/message";
import { indexToolData, type Live } from "@/lib/chat/tool-part";

const T_OPTIONS = keyPrefix(($) => $.documents.tasks);

/**
 * The tasks the conversation delegated to subagents, newest first, each a line that opens
 * to everything its subagent did. They run in the background while the chat goes on,
 * and the feed keeps them current.
 */
export function TasksPanel() {
  const conversationId = useConversationId();

  return conversationId === null ? (
    <NoTasks />
  ) : (
    <ConversationTasks conversationId={conversationId} />
  );
}

function NoTasks({ loading = false }: { loading?: boolean }) {
  const { t } = useTranslation(undefined, T_OPTIONS);

  return (
    <StatusPanel
      icon={BotIcon}
      loading={loading}
      title={t(($) => $.emptyTitle)}
      description={t(($) => $.emptyDescription)}
      className="h-full"
    />
  );
}

function ConversationTasks({ conversationId }: { conversationId: string }) {
  const client = useQueryClient();
  const { data: tasks, isPending } = useQuery(taskQueries.list(conversationId));

  useEffect(() => syncTaskQueries(client, conversationId), [client, conversationId]);

  if (isPending || !tasks?.length) return <NoTasks loading={isPending} />;

  return (
    <ScrollArea className="h-full">
      <Trace className="p-4">
        {tasks.toReversed().map((task) => (
          <TaskLine key={task.id} conversationId={conversationId} task={task} />
        ))}
      </Trace>
    </ScrollArea>
  );
}

/** A task as a line tagged with its subagent that stays closed until the user opens it to the run. */
function TaskLine({ conversationId, task }: { conversationId: string; task: DelegatedTask }) {
  const { t } = useTranslation(undefined, T_OPTIONS);
  const running = task.status === "running";
  const stop = useMutation(taskMutations.stop());
  const outcome = running ? null : (task.outcome ?? "error");

  return (
    <TraceStepCollapsible
      icon={<TaskIcon outcome={outcome} />}
      tag={<TaskTag name={task.agent_name} />}
      title={task.prompt}
      status={running ? "running" : undefined}
      description={t(($) => $.status[outcome ?? "running"])}
      contentClassName="flex flex-col gap-3"
    >
      {running && (
        <TooltipButton
          label={t(($) => $.stop)}
          className="self-end"
          disabled={stop.isPending}
          onClick={() => stop.mutate({ conversationId, taskId: task.id })}
        >
          <SquareIcon />
        </TooltipButton>
      )}
      <TaskTranscript conversationId={conversationId} task={task} />
    </TraceStepCollapsible>
  );
}

/**
 * What the task's subagent did so far, rendered like the chat: the prompts it got,
 * and its replies with their steps, where only the last one still works.
 */
function TaskTranscript({ conversationId, task }: { conversationId: string; task: DelegatedTask }) {
  const { data: messages } = useQuery(taskQueries.messages(conversationId, task.id));
  const running = task.status === "running";

  if (!messages) return task.output && <MarkdownText>{task.output}</MarkdownText>;

  const last = messages.at(-1);
  const processing = isProcessing(last, running);

  return (
    <>
      {messages.map((message) =>
        message.role === "assistant" ? (
          <TaskReply
            key={message.id}
            message={message}
            live={running && message === last ? "streaming" : "stale"}
            processing={processing && message === last}
          />
        ) : (
          <Message key={message.id} align="end">
            <MessageContent>
              <UserBubble text={joinTextParts(message.parts) ?? ""} />
            </MessageContent>
          </Message>
        ),
      )}
      {processing && last?.role !== "assistant" && <ProcessingTrace />}
    </>
  );
}

interface TaskReplyProps {
  message: ChatMessage;
  live: Live;
  processing: boolean;
}

function TaskReply({ message, live, processing }: TaskReplyProps) {
  const toolData = indexToolData(message.parts);

  return (
    <Message>
      <MessageContent>
        <MessageLiveProvider value={live}>
          <ReplyBlocks
            parts={message.parts}
            live={live}
            processing={processing}
            renderPart={(part, key) => (
              <MessagePart key={key} part={part} toolData={toolData} prompt={false} />
            )}
          />
        </MessageLiveProvider>
      </MessageContent>
    </Message>
  );
}
