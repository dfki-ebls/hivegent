import { fireEvent, screen } from "@testing-library/react";
import { expect, it, vi } from "vitest";

import { DictateButton } from "@/components/chat/composer/dictate-button";
import { renderWithQueries, settle } from "@/test/render";

const { available, start } = vi.hoisted(() => {
  const available = vi.fn<() => Promise<string>>();
  const start = vi.fn<(processLocally: boolean) => void>();

  class Recognition extends EventTarget {
    static available = available;
    declare processLocally: boolean;

    start() {
      start(this.processLocally);
    }

    stop() {}
  }

  // The component detects on-device support on the prototype.
  Object.assign(Recognition.prototype, { processLocally: false });
  vi.stubGlobal("SpeechRecognition", Recognition);

  return { available, start };
});

it.each([
  { status: "available", starts: true },
  { status: "downloadable", starts: false },
])("uses only installed speech recognition when availability is $status", async (test) => {
  start.mockClear();
  available.mockResolvedValueOnce(test.status);
  renderWithQueries(<DictateButton onText={vi.fn<(text: string) => void>()} />);

  fireEvent.click(screen.getByRole("button", { name: "Dictate" }));
  await settle();

  expect(available).toHaveBeenLastCalledWith(expect.objectContaining({ processLocally: true }));
  expect(start.mock.calls).toEqual(test.starts ? [[true]] : []);
});
