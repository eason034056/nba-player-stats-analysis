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

/**
 * Word above a probability bar that already says "Model".
 * A closed gate says "Combined", because that percent is the blend with the
 * projection term removed. A missing gate keeps "Model".
 */
export function probabilitySourceLabel(modelGate: string | null | undefined): "Model" | "Combined" {
  return modelGateStatus(modelGate) === "ineligible" ? "Combined" : "Model";
}

/**
 * Word to add on a card that has no source label today.
 * Only a closed gate gets one. Eligible and missing stay unlabeled.
 */
export function closedRateLabel(modelGate: string | null | undefined): "Combined" | null {
  return probabilitySourceLabel(modelGate) === "Combined" ? "Combined" : null;
}
