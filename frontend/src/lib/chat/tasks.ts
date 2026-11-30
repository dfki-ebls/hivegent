import { z } from "zod";

/** How a delegated task ended (see backend `DelegationOutcome`). */
export const TaskOutcomeSchema = z.enum([
  "ok",
  "timeout",
  "budget",
  "failed",
  "contained",
  "cancelled",
  "error",
]);
export type TaskOutcome = z.infer<typeof TaskOutcomeSchema>;
