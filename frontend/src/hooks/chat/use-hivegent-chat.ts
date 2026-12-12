import { Chat } from "@ai-sdk/react";
import { DefaultChatTransport } from "ai";
import { useEffect } from "react";
import { useChatInstance } from "@/components/chat/chat-context";
import { chatFetch } from "@/api/client";
import { chatUrl, getConversationMessages, parseMessages, turnUrl } from "@/api/conversations";
import { isChatBusy, settleTurn, shouldContinueRun } from "@/lib/chat/chat-utils";
import { type ChatMessage, messageSchemas } from "@/lib/chat/message";
import { onConversationActivity } from "@/stores/jobs-store";
/**
 * The transport of a conversation, which sends only the new message (none for
 * a regenerate or a compaction) plus the operation, since the server loads the
 * history from its store and forks or appends at the message `messageId` addresses.
 *
 * The body is the SDK's own: a new user message names its documents in its
 * metadata, and the server runs everything else, a regenerate, the
 * post-approval continuation the SDK issues itself, and a compaction included,
 * with the user's preferences and the documents of the question it answers.
 * A per-call body only adds a flag to its own request, such as `compact`,
 * which addresses no message since it compacts the active path.
 *
 * A turn runs on at the server when the client stops reading, so a reload
 * follows it again at its own route, from its first chunk. The SDK takes the
 * replay as one, so it rebuilds the reply from scratch rather than adding it to
 * whatever the client held. A turn that ended since is not followed, so
 * *onNoTurn* reads the history again.
 */
function transportOf(conversationId: string, onNoTurn: () => void) {
  const transport = new DefaultChatTransport<ChatMessage>({
    api: chatUrl(conversationId),
    fetch: chatFetch,
    prepareReconnectToStreamRequest: () => ({ api: turnUrl(conversationId) }),
    prepareSendMessagesRequest: ({ id, messages, body, trigger, messageId }) => {
      const compact = body?.compact === true;
      const last = compact || trigger === "regenerate-message" ? undefined : messages.at(-1);
      // An edit passes a whole message, whose `messageId` the SDK keeps on it.
      const message = last && {
        id: last.id,
        role: last.role,
        parts: last.parts,
        metadata: last.metadata,
      };

      return {
        body: {
          ...body,
          id,
          messages: message ? [message] : [],
          trigger,
          messageId: compact ? undefined : messageId,
        },
      };
    },
  });
  const reconnect = transport.reconnectToStream.bind(transport);

  transport.reconnectToStream = async (options) => {
    const stream = await reconnect(options);

    if (stream === null) onNoTurn();

    return stream;
  };

  return transport;
}

/**
 * The chat of one conversation, which starts from its stored *messages*.
 *
 * Every turn ends on its stored version, which replaces what streamed, so the
 * transcript is the one a reload shows, ids included.
 */
function createChat(id: string, messages: ChatMessage[]): Chat<ChatMessage> {
  // The stored version of the turn streaming now once it arrived, undefined when invalid.
  let stored: Promise<ChatMessage[] | undefined> | undefined;
  const reload = () => {
    const read = chat.messages;

    void getConversationMessages(id).then((loaded) => {
      // Unless the user moved on meanwhile.
      if (chat.messages === read) chat.messages = loaded;
    });
  };
  const chat: Chat<ChatMessage> = new Chat<ChatMessage>({
    id,
    messages,
    transport: transportOf(id, reload),
    // The server stores every user message under the id it was sent with.
    generateId: () => crypto.randomUUID(),
    // Streamed messages are validated like stored ones.
    messageMetadataSchema: messageSchemas.metadataSchema,
    dataPartSchemas: messageSchemas.dataSchemas,
    sendAutomaticallyWhen: shouldContinueRun,
    // The backend logs the run error but streams only a generic one,
    // so the messages recover the inputs that caused the failure.
    onError: (error) =>
      console.error("Chat request failed", { conversationId: id, error, messages: chat.messages }),
    onData: (part) => {
      if (part.type === "data-turn") {
        stored = parseMessages(part.data).catch(() => undefined);
      }
    },
    onFinish: ({ message, isAbort, isError }) => {
      const turn = stored;

      stored = undefined;

      // The server ends a stream without the turn when its token expires, so
      // it is followed again, with a fresh token.
      if (turn === undefined) {
        if (!isAbort && !isError) void chat.resumeStream();

        return;
      }

      void turn.then((settled) => {
        const next = settled && settleTurn(chat.messages, settled, message.id);

        if (next) chat.messages = next;
        else reload();
      });
    },
  });

  return chat;
}

/**
 * One chat per conversation, created once for the component keyed by its id.
 *
 * While it is idle, it follows a turn it did not start, such as one the
 * conversation woke itself for the reports of its delegated tasks, or one of another tab.
 */
export function useHivegentChat(id: string, messages: ChatMessage[]) {
  const chat = useChatInstance(() => createChat(id, messages));

  useEffect(() => {
    // A turn the feed announces while the chat streams is followed once it settled.
    let pending = false;
    const follow = () => {
      if (!pending || isChatBusy(chat.status)) return;

      pending = false;
      void chat.resumeStream();
    };
    const offActivity = onConversationActivity(id, "turn", () => {
      pending = true;
      follow();
    });
    // The SDK publishes its status before running its stream cleanup.
    const offStatus = chat["~registerStatusCallback"](() => queueMicrotask(follow));

    return () => {
      offActivity();
      offStatus();
    };
  }, [chat, id]);

  return chat;
}
