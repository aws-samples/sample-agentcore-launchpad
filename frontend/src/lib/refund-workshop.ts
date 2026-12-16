import { emptyAgentForm, type AgentForm } from "./agent-spec";
import type { RefundWorkshop } from "./api";

export type ReadyLab = Extract<RefundWorkshop, { enabled: true }>;

// No parser or field merge on import. Accept only this version's canonical,
// environment-free bytes, then construct a fresh form from the trusted response.
export const recipeText = (lab: ReadyLab) => JSON.stringify(lab.recipe, null, 2) + "\n";

export async function matchesRecipe(file: File, lab: ReadyLab): Promise<boolean> {
  const expected = new TextEncoder().encode(recipeText(lab));
  if (file.size !== expected.length || file.size > 64 * 1024) return false;
  const actual = new Uint8Array(await file.arrayBuffer());
  return actual.length === expected.length && actual.every((byte, i) => byte === expected[i]);
}

export function refundForm(lab: ReadyLab, project: string): AgentForm {
  return {
    ...emptyAgentForm("zip_runtime"), name: lab.name, refundWorkshop: true, refundProject: project,
    modelId: lab.recipe.runtime.model_id, systemPrompt: lab.recipe.runtime.system_prompt,
    modelSource: "bedrock", protocol: "http", strandsHarness: true, longTerm: false,
    sessionFs: false, agentContext: null, inbound: "iam",
  };
}
