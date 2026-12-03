/**
 * model-gate.ts
 *
 * The API sends `model_gate` as a reason string. This module is the only
 * place that turns that string into the sentence a person reads.
 * Missing and eligible stay quiet. Any other present string is ineligible.
 */

export const MODEL_INELIGIBLE_COPY =
  "The model for this market hasn't beaten the line yet, so no model-based pick.";

export type ModelGateStatus = "missing" | "eligible" | "ineligible";

/** Classify a parsed gate. Null and undefined are the same missing state. */
export function modelGateStatus(modelGate: string | null | undefined): ModelGateStatus {
  if (typeof modelGate !== "string") return "missing";
  if (modelGate === "eligible") return "eligible";
  return "ineligible";
}

/**
 * The sentence to show, or null when the field is absent or the market is eligible.
 * The raw reason, such as "ineligible: no recorded edge vs line", is never returned.
 */
export function modelIneligibleCopy(modelGate: string | null | undefined): string | null {
  return modelGateStatus(modelGate) === "ineligible" ? MODEL_INELIGIBLE_COPY : null;
}
