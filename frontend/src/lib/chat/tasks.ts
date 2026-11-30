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

/** A subagent's report where the main agent received it (see backend `TaskReport`). */
export const TaskReportSchema = z.object({
  task_id: z.string(),
  agent_name: z.string(),
  outcome: TaskOutcomeSchema,
  content: z.string(),
});
export type TaskReport = z.infer<typeof TaskReportSchema>;
