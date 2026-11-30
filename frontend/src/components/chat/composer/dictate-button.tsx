import { useMutation } from "@tanstack/react-query";
import { MicIcon, SquareIcon } from "lucide-react";
import { useEffect, useRef, useState } from "react";
import { useTranslation } from "react-i18next";
import { InputGroupButton } from "@/components/ui/input-group";
import { Spinner } from "@/components/common/spinner";
import { WithTooltip } from "@/components/common/tooltip-button";
import { LANGUAGE } from "@/i18n";

/** The part of the Web Speech API the DOM library does not declare yet. */
interface SpeechRecognition extends EventTarget {
  continuous: boolean;
  lang: string;
  processLocally: boolean;
  start(): void;
  stop(): void;
  addEventListener(type: "result", listener: (event: SpeechRecognitionEvent) => void): void;
  addEventListener(type: "end" | "error", listener: () => void): void;
}

interface SpeechRecognitionConstructor {
  new (): SpeechRecognition;
  available?: (options: {
    langs: string[];
    processLocally: true;
    quality: "dictation";
  }) => Promise<"unavailable" | "downloadable" | "downloading" | "available">;
}

declare global {
  interface Window {
    SpeechRecognition?: SpeechRecognitionConstructor;
    webkitSpeechRecognition?: SpeechRecognitionConstructor;
  }
}

const Recognition = window.SpeechRecognition ?? window.webkitSpeechRecognition;

/** The browser's speech recognition, only where it never streams audio to a vendor's service. */
const OnDeviceRecognition =
  Recognition?.available && "processLocally" in Recognition.prototype ? Recognition : undefined;

const canRecord = "MediaRecorder" in window && "mediaDevices" in navigator;

interface DictateButtonProps {
  onText: (text: string) => void;
  /** Transcribes a recording where the browser cannot recognize speech itself. */
  transcribe?: (audio: Blob) => Promise<string>;
}

/**
 * Dictates into the draft, with the browser's on-device speech recognition or a recording,
 * and renders nothing where neither can run.
 */
export function DictateButton({ onText, transcribe }: DictateButtonProps) {
  const { t } = useTranslation();
  const [listening, setListening] = useState(false);
  const canTranscribe = canRecord && transcribe !== undefined;
  const availability = useMutation({
    mutationFn: async (Constructor: SpeechRecognitionConstructor) => {
      const status = await Constructor.available?.({
        langs: [LANGUAGE],
        processLocally: true,
        quality: "dictation",
      });

      if (status !== "available") {
        throw new Error(
          canTranscribe
            ? t(($) => $.chat.composer.dictationRecordInstead)
            : t(($) => $.chat.composer.dictationUnavailable),
        );
      }

      return Constructor;
    },
  });
  // A failed transcription raises the mutation toast, the draft stays as it was.
  const transcription = useMutation({
    mutationFn: async (audio: Blob) => (transcribe ? transcribe(audio) : ""),
    onSuccess: (text) => text && onText(text),
  });
  const stopRef = useRef<(() => void) | null>(null);
  // Whether the composer is still mounted, so a microphone never opens after it left.
  const mountedRef = useRef(false);

  useEffect(() => {
    mountedRef.current = true;

    return () => {
      mountedRef.current = false;
      stopRef.current?.();
    };
  }, []);

  // If on-device recognition is unavailable, the next click uses the configured server.
  const onDevice = availability.isError && canTranscribe ? undefined : OnDeviceRecognition;

  const recognize = (Constructor: SpeechRecognitionConstructor) => {
    setListening(true);
    const recognition = new Constructor();
    recognition.continuous = true;
    recognition.processLocally = true;
    recognition.lang = LANGUAGE;
    recognition.addEventListener("result", (event) => {
      const final = Array.from(event.results)
        .slice(event.resultIndex)
        .filter((result) => result.isFinal);
      const text = final.map((result) => result[0]?.transcript ?? "").join("");
      if (text) onText(text);
    });
    // Dropping the stop callback releases the recognition with the listening session.
    const end = () => {
      stopRef.current = null;
      setListening(false);
    };
    recognition.addEventListener("end", end);
    recognition.addEventListener("error", end);
    recognition.start();
    stopRef.current = () => recognition.stop();
  };

  const record = async () => {
    const stream = await navigator.mediaDevices.getUserMedia({ audio: true });

    if (!mountedRef.current) {
      for (const track of stream.getTracks()) track.stop();
      return;
    }

    const recorder = new MediaRecorder(stream);
    const chunks: Blob[] = [];
    recorder.addEventListener("dataavailable", (event) => chunks.push(event.data));
    recorder.addEventListener("stop", () => {
      for (const track of stream.getTracks()) track.stop();
      stopRef.current = null;
      setListening(false);
      transcription.mutate(new Blob(chunks, { type: recorder.mimeType }));
    });
    recorder.start();
    stopRef.current = () => recorder.state === "recording" && recorder.stop();
  };

  const toggle = () => {
    if (listening) {
      stopRef.current?.();
      return;
    }

    if (onDevice) {
      // A callback of `mutate` is dropped once the composer unmounted.
      availability.mutate(onDevice, { onSuccess: recognize });
      return;
    }

    setListening(true);
    record().catch(() => setListening(false));
  };

  if (!onDevice && !canTranscribe) return null;

  const pending = availability.isPending || transcription.isPending;

  return (
    <WithTooltip label={t(($) => $.chat.composer.dictate)}>
      <InputGroupButton
        size="icon-sm"
        variant={listening ? "destructive" : "ghost"}
        aria-pressed={listening}
        disabled={pending}
        onClick={toggle}
      >
        {pending ? <Spinner /> : listening ? <SquareIcon /> : <MicIcon />}
      </InputGroupButton>
    </WithTooltip>
  );
}
