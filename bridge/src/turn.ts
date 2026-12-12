/** Platform-agnostic turn handler: map thread → conversation, stream the reply. */

import type { Message, MessageContext, Thread } from "chat";

import type { BridgeConfig } from "./config.js";
import type { ServiceTokenProvider } from "./hivegent/auth.js";
import { ConversationNotFoundError, chat, follow } from "./hivegent/client.js";
import { parseHivegentStream, type Reopen } from "./hivegent/stream.js";

// EU AI Act Article 50(1) and (5): the first reply of every conversation tells
// the reader that an AI system is answering, as the web UI's persistent notice does.
const AI_DISCLOSURE = "_Hivegent is AI and can make mistakes. Please double-check responses._";

const TURN_ERROR = "⚠️ Hivegent could not answer, please try again.";

/** Per-thread state persisted by the Chat SDK (maps to a hivegent conversation). */
export interface ThreadState extends Record<string, unknown> {
  hivegentConversationId?: string;
}

export interface TurnDeps {
  cfg: BridgeConfig;
  token?: ServiceTokenProvider;
}

export function createTurnHandler(
  deps: TurnDeps,
): (thread: Thread<ThreadState>, message: Message, context?: MessageContext) => Promise<void> {
  const { cfg, token } = deps;

  async function runChat(
    existing: string | undefined,
    text: string,
    accessToken: string | undefined,
  ): Promise<{ response: Response; conversationId: string }> {
    const conversationId = existing ?? crypto.randomUUID();

    try {
      return { response: await chat(conversationId, text, accessToken, cfg), conversationId };
    } catch (err) {
      // An id another identity holds, e.g. after the service identity changed.
      if (existing && err instanceof ConversationNotFoundError) {
        return runChat(undefined, text, accessToken);
      }

      throw err;
    }
  }

  return async function handleTurn(
    thread: Thread<ThreadState>,
    message: Message,
    context?: MessageContext,
  ): Promise<void> {
    // The state read and token fetch are independent round-trips, the typing indicator needs none.
    thread.startTyping().catch(logTypingError);

    try {
      const [state, accessToken] = await Promise.all([
        thread.state,
        token ? token.getToken() : Promise.resolve(undefined),
      ]);

      const existing = state?.hivegentConversationId;
      const text = [...(context?.skipped ?? []), message].map((item) => item.text).join("\n\n");
      const { response, conversationId } = await runChat(existing, text, accessToken);
      const reopen: Reopen = async () => follow(conversationId, await token?.getToken(), cfg);

      // Saved only once the disclosure is out, so a failed first post is disclosed again on the retry.
      if (conversationId !== existing) {
        await thread.post(AI_DISCLOSURE);
        await thread.setState({ hivegentConversationId: conversationId });
      }

      await thread.post(relay(thread, response, reopen));
    } catch (err) {
      console.error("turn failed", err);
      await thread.post(TURN_ERROR);
    }
  };
}

function logTypingError(err: unknown): void {
  console.error("typing indicator failed", err);
}

/** Reduce the hivegent stream to answer text, showing tool activity as typing status. */
async function* relay(
  thread: Thread<ThreadState>,
  response: Response,
  reopen: Reopen,
): AsyncGenerator<string> {
  let label: string | undefined;

  for await (const event of parseHivegentStream(response, reopen)) {
    if (event.kind === "status") {
      if (event.label !== label) {
        label = event.label;
        thread.startTyping(label).catch(logTypingError);
      }

      continue;
    }

    if (event.kind === "error") {
      yield `⚠️ ${event.text}`;
      return;
    }

    yield event.text;
  }
}
