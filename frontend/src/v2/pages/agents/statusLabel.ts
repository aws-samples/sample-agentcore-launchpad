import type { TFunction } from "i18next";

/** An agent's status, in the words the list and the detail page share. */
export const agentStatusLabel = (status: string, t: TFunction): string =>
  t(`v2.agents.list.status.${status}`, { defaultValue: status });

/** A job's or a deployment's status (queued, running, succeeded, failed); a value not known here stays as it is. */
export const jobStatusLabel = (status: string, t: TFunction): string =>
  t(`v2.workspaces.jobStatus.${status}`, { defaultValue: status });

const AWS_STATUS: Record<string, string> = {
  READY: "ready",
  CREATING: "deploying",
  UPDATING: "deploying",
  CREATE_FAILED: "failed",
  UPDATE_FAILED: "failed",
  DELETE_FAILED: "failed",
  DELETING: "deleting",
};

/** What AWS reports for a runtime version or endpoint, in the same words; a value not known here stays as it is. */
export const awsStatusLabel = (status: string | null | undefined, t: TFunction): string =>
  !status ? "—" : AWS_STATUS[status] ? agentStatusLabel(AWS_STATUS[status], t) : status;
