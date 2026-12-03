import { Plus } from "lucide-react";
import { useState } from "react";
import { useTranslation } from "react-i18next";
import { useSearchParams } from "react-router-dom";

import { useAuth } from "../../../auth/auth-context";
import {
  api,
  type GovernanceGatewayDetail,
  type GuardrailAvailableProvider,
  type GuardrailCatalog,
  type GuardrailProvider,
  type GuardrailProviderResult,
} from "../../../lib/api";
import { governanceError } from "../../../lib/governance";
import { GUARDRAIL_EFFECTS, isRedactEffect } from "../../../lib/guardrails";
import { useLoad, useV2Toast } from "../../hooks";
import {
  Alert,
  Button,
  Card,
  type Column,
  Confirm,
  Descriptions,
  Field,
  LinkButton,
  Modal,
  Select,
  Table,
  Tag,
} from "../../ui";
import { JsonBlock, SharedEngineAck, StatusTag } from "./widgets";

type Editing = { provider: GuardrailAvailableProvider; existing: GuardrailProvider | null };

/**
 * Guardrails of one Gateway's Policy Engine: the registered guardrail providers
 * (built-in Amazon Bedrock Guardrails + third-party vendors, keys in AgentCore
 * Identity), whether the gateway role can run their checks, the guardrail policies,
 * and what each of the four effects does. Registering a vendor is admin-only.
 */
export function GuardrailsSection({ gateway, refreshTick }: { gateway: GovernanceGatewayDetail; refreshTick: number }) {
  const { t } = useTranslation();
  const toast = useV2Toast();
  const { isAdmin } = useAuth();
  const [, setParams] = useSearchParams();
  const [tick, setTick] = useState(0);
  const [editing, setEditing] = useState<Editing | null>(null);
  const [removing, setRemoving] = useState<GuardrailProvider | null>(null);
  const [busy, setBusy] = useState(false);
  const [sharedAck, setSharedAck] = useState(false);
  const { data, loading, error, reload } = useLoad(
    () => api.getGovernanceGuardrails(gateway.id).catch((err: unknown) => Promise.reject(new Error(governanceError(err)))),
    `gov-guardrails:${gateway.id}:${refreshTick}:${tick}`,
  );
  const needsShared = gateway.shared_gateways.length > 1;
  const acknowledged = needsShared ? gateway.shared_gateways.map((item) => item.id) : [];
  const engineMissing = !gateway.policy_engine || gateway.policy_engine.missing;

  const remove = async () => {
    if (!removing) return;
    setBusy(true);
    try {
      await api.deleteGovernanceGuardrailProvider(gateway.id, removing.id, { acknowledged_gateway_ids: acknowledged });
      toast("success", t("v2.governance.guardrails.removed", { provider: removing.label }));
      setTick((n) => n + 1);
    } catch (removeError) {
      toast("error", governanceError(removeError));
    } finally {
      setBusy(false);
      setRemoving(null);
    }
  };

  if (engineMissing) {
    return (
      <Card title={t("v2.governance.guardrails.title")} testId="v2-governance-guardrails">
        <Alert tone="warn">{t("v2.governance.guardrails.noEngine")}</Alert>
      </Card>
    );
  }
  if (error) {
    return (
      <Alert tone="error" action={<LinkButton onClick={reload}>{t("v2.common.retry")}</LinkButton>}>
        {error}
      </Alert>
    );
  }

  const providerColumns: Column<GuardrailProvider>[] = [
    {
      key: "provider",
      title: t("v2.governance.guardrails.colProvider"),
      render: (provider) => (
        <>
          <b>{provider.label}</b>
          <span className="sub mono">{provider.id}</span>
        </>
      ),
    },
    {
      key: "status",
      title: t("v2.governance.colStatus"),
      render: (provider) =>
        provider.failed ? (
          <>
            <Tag tone="red">{t("v2.governance.guardrails.failed")}</Tag>
            <span className="sub v2-governance-err">{provider.status_reason}</span>
          </>
        ) : provider.builtin ? (
          <Tag tone="blue">{t("v2.governance.guardrails.builtin")}</Tag>
        ) : (
          <Tag tone="green">{t("v2.governance.guardrails.registered")}</Tag>
        ),
    },
    {
      key: "endpoint",
      title: t("v2.governance.guardrails.colEndpoint"),
      render: (provider) => <span className="mono v2-governance-break">{provider.url ?? "—"}</span>,
    },
    {
      key: "credential",
      title: t("v2.governance.guardrails.colCredential"),
      render: (provider) => (
        <>
          <span>{t(`v2.governance.guardrails.credential.${provider.credential.type}`)}</span>
          {provider.credential.name && <span className="sub mono">{provider.credential.name}</span>}
        </>
      ),
    },
    {
      key: "checks",
      title: t("v2.governance.guardrails.colChecks"),
      render: (provider) => (
        <span title={provider.checks.join("\n")}>{t("v2.governance.guardrails.checkCount", { count: provider.checks.length })}</span>
      ),
    },
    {
      key: "ops",
      title: t("v2.common.actions"),
      className: "right",
      render: (provider) => {
        if (provider.builtin) return <span className="v2-muted">{t("v2.governance.guardrails.managedByService")}</span>;
        const meta = data?.available_providers.find((item) => item.id === provider.id);
        const blocked = !isAdmin || !gateway.managed || (needsShared && !sharedAck);
        const reason = !isAdmin
          ? t("v2.governance.guardrails.adminOnly")
          : !gateway.managed
            ? t("governance.blockers.notManaged")
            : needsShared && !sharedAck
              ? t("governance.blockers.sharedAck")
              : undefined;
        return (
          <div className="v2-actions">
            <LinkButton
              disabled={blocked || !meta}
              title={reason}
              onClick={() => meta && setEditing({ provider: meta, existing: provider })}
              testId={`v2-guardrail-provider-edit-${provider.id}`}
            >
              {t("v2.common.edit")}
            </LinkButton>
            <LinkButton
              danger
              disabled={blocked}
              title={reason}
              onClick={() => setRemoving(provider)}
              testId={`v2-guardrail-provider-remove-${provider.id}`}
            >
              {t("v2.governance.guardrails.remove")}
            </LinkButton>
          </div>
        );
      },
    },
  ];

  const unregistered = (data?.available_providers ?? []).filter((item) => !item.registered);
  const registerBlocked = !isAdmin || !gateway.managed || (needsShared && !sharedAck) || unregistered.length === 0;
  const guardrailPolicies = data?.policies ?? [];

  return (
    <>
      {data?.engine && data.engine.status !== "ACTIVE" && (
        <Alert tone={data.engine.status.endsWith("FAILED") ? "error" : "info"}>
          <span className="v2-row">
            <StatusTag status={data.engine.status} />
            {data.engine.status_reasons.join("; ") || t("v2.governance.guardrails.engineSettling")}
          </span>
        </Alert>
      )}
      {data?.iam && data.iam.status !== "pass" && (
        <Alert tone={data.iam.status === "fail" ? "error" : "warn"}>
          <b>{t(`v2.governance.guardrails.iam.${data.iam.status}`)}</b>{" "}
          {t("v2.governance.guardrails.iam.body", { actions: data.iam.missing_actions.join(", ") })}
          <JsonBlock value={data.iam.remediation} />
        </Alert>
      )}
      {needsShared && <SharedEngineAck gateway={gateway} checked={sharedAck} onChange={setSharedAck} t={t} />}

      <Card
        title={t("v2.governance.guardrails.providers")}
        sub={t("v2.governance.guardrails.providersSub")}
        end={
          <Button
            kind="primary"
            size="sm"
            disabled={registerBlocked}
            title={!isAdmin ? t("v2.governance.guardrails.adminOnly") : undefined}
            onClick={() => unregistered[0] && setEditing({ provider: unregistered[0], existing: null })}
            testId="v2-guardrail-provider-register"
          >
            <Plus size={14} aria-hidden="true" />
            {t("v2.governance.guardrails.register")}
          </Button>
        }
        testId="v2-governance-guardrails"
      >
        <Table
          columns={providerColumns}
          rows={data?.providers ?? []}
          rowKey={(provider) => provider.id}
          loading={loading && !data}
          empty={t("v2.governance.guardrails.noProviders")}
        />
        <div className="v2-governance-foot">{t("v2.governance.guardrails.failClosed")}</div>
      </Card>

      <Card
        title={t("v2.governance.guardrails.policies")}
        sub={t("v2.governance.guardrails.policiesSub")}
        end={
          <Button
            size="sm"
            disabled={!gateway.managed}
            title={!gateway.managed ? t("governance.blockers.notManaged") : undefined}
            onClick={() => setParams({ view: "policy", gateway: gateway.id, model: "guardrail" })}
            testId="v2-guardrail-new-policy"
          >
            <Plus size={14} aria-hidden="true" />
            {t("v2.governance.guardrails.newPolicy")}
          </Button>
        }
      >
        <Table
          columns={[
            {
              key: "name",
              title: t("v2.governance.colPolicy"),
              render: (policy) => (
                <LinkButton onClick={() => setParams({ view: "policy", gateway: gateway.id, policy: policy.id })}>
                  {policy.name}
                </LinkButton>
              ),
            },
            { key: "effect", title: t("v2.governance.guardrails.colEffect"), render: (policy) => <Tag tone="blue">{policy.effect ?? "—"}</Tag> },
            {
              key: "actions",
              title: t("v2.governance.colActions"),
              render: (policy) => <span className="mono v2-governance-break">{policy.actions.join(", ") || "—"}</span>,
            },
            { key: "mode", title: t("v2.governance.colPolicyMode"), render: (policy) => <StatusTag status={policy.enforcement_mode} /> },
            { key: "status", title: t("v2.governance.colStatus"), render: (policy) => <StatusTag status={policy.status} /> },
          ]}
          rows={guardrailPolicies}
          rowKey={(policy) => policy.id}
          loading={loading && !data}
          empty={t("v2.governance.guardrails.noPolicies")}
        />
      </Card>

      <Card title={t("v2.governance.guardrails.effects")} sub={t("v2.governance.guardrails.effectsSub")}>
        <Descriptions
          one
          items={GUARDRAIL_EFFECTS.map((effect) => ({
            label: effect,
            value: (
              <span>
                {t(`v2.governance.guardrails.effectDesc.${effect}`)}
                {isRedactEffect(effect) && (
                  <span className="v2-muted">
                    {" "}
                    {t("v2.governance.guardrails.redactChecks", {
                      checks: (data?.checks ?? []).filter((check) => check.redact).map((check) => check.name).join(", ") || "—",
                    })}
                  </span>
                )}
              </span>
            ),
          }))}
        />
      </Card>

      {editing && data && (
        <ProviderDialog
          gateway={gateway}
          catalog={data}
          editing={editing}
          acknowledged={acknowledged}
          onSwitch={(provider) => setEditing({ provider, existing: null })}
          onClose={() => setEditing(null)}
          onDone={() => {
            setEditing(null);
            setTick((n) => n + 1);
          }}
        />
      )}
      <Confirm
        open={removing !== null}
        title={t("v2.governance.guardrails.removeTitle")}
        body={t("v2.governance.guardrails.removeBody", { provider: removing?.label ?? "" })}
        confirmLabel={t("v2.governance.guardrails.remove")}
        danger
        busy={busy}
        onConfirm={() => void remove()}
        onClose={() => setRemoving(null)}
      />
    </>
  );
}

function ProviderDialog({
  gateway,
  catalog,
  editing,
  acknowledged,
  onSwitch,
  onClose,
  onDone,
}: {
  gateway: GovernanceGatewayDetail;
  catalog: GuardrailCatalog;
  editing: Editing;
  acknowledged: string[];
  onSwitch: (provider: GuardrailAvailableProvider) => void;
  onClose: () => void;
  onDone: () => void;
}) {
  const { t } = useTranslation();
  const toast = useV2Toast();
  const { provider, existing } = editing;
  const [source, setSource] = useState<"new" | "existing">("new");
  const [apiKey, setApiKey] = useState("");
  const [arn, setArn] = useState("");
  const [url, setUrl] = useState(existing && existing.url !== provider.default_url ? existing.url ?? "" : "");
  const [resetUrl, setResetUrl] = useState(false);
  const [busy, setBusy] = useState(false);
  const [rejected, setRejected] = useState<GuardrailProviderResult | null>(null);

  const keyGiven = source === "new" ? apiKey.trim().length > 0 : arn.trim().length > 0;
  const urlMissing = provider.url_required && !existing && url.trim().length === 0;
  const blockers: string[] = [];
  if (!existing && !keyGiven) blockers.push(t("v2.governance.guardrails.needKey"));
  if (urlMissing) blockers.push(t("v2.governance.guardrails.needUrl"));
  if (existing && !keyGiven && !url.trim() && !resetUrl) blockers.push(t("v2.governance.guardrails.nothingToChange"));

  const submit = async () => {
    setBusy(true);
    setRejected(null);
    try {
      const result = await api.putGovernanceGuardrailProvider(gateway.id, provider.id, {
        api_key: source === "new" && apiKey.trim() ? apiKey.trim() : null,
        credential_provider_arn: source === "existing" && arn.trim() ? arn.trim() : null,
        url: url.trim() || null,
        reset_url: resetUrl,
        acknowledged_gateway_ids: acknowledged,
        expected_engine_updated_at: catalog.engine?.updated_at ?? null,
      });
      setApiKey("");
      if (result.registered) {
        toast("success", t("v2.governance.guardrails.saved", { provider: provider.label }));
        onDone();
      } else {
        setRejected(result);
      }
    } catch (saveError) {
      toast("error", governanceError(saveError));
    } finally {
      setBusy(false);
    }
  };

  const choices = catalog.available_providers.filter((item) => !item.registered);
  return (
    <Modal
      open
      title={existing ? t("v2.governance.guardrails.editTitle", { provider: provider.label }) : t("v2.governance.guardrails.registerTitle")}
      onClose={onClose}
      testId="v2-guardrail-provider-dialog"
      footer={
        <>
          <Button onClick={onClose}>{t("v2.common.cancel")}</Button>
          <Button
            kind="primary"
            disabled={busy || blockers.length > 0}
            title={blockers.join(" · ") || undefined}
            onClick={() => void submit()}
            testId="v2-guardrail-provider-save"
          >
            {busy ? t("v2.governance.guardrails.verifying") : t("v2.common.save")}
          </Button>
        </>
      }
    >
      <div className="v2-form">
        {!existing && (
          <Field label={t("v2.governance.guardrails.colProvider")}>
            <Select
              value={provider.id}
              options={choices.map((item) => ({ value: item.id, label: `${item.label} (${item.id})` }))}
              onChange={(value) => {
                const next = choices.find((item) => item.id === value);
                if (next) onSwitch(next);
              }}
            />
          </Field>
        )}
        <Field label={t("v2.governance.guardrails.credentialSource")}>
          <Select
            value={source}
            options={[
              { value: "new", label: t("v2.governance.guardrails.sourceNew") },
              { value: "existing", label: t("v2.governance.guardrails.sourceExisting") },
            ]}
            onChange={(value) => setSource(value as "new" | "existing")}
          />
        </Field>
        {source === "new" ? (
          <Field
            label={t("v2.governance.guardrails.apiKey")}
            required={!existing}
            hint={existing ? t("v2.governance.guardrails.apiKeyRotateHint") : t("v2.governance.guardrails.apiKeyHint")}
          >
            <input
              className="v2-input mono"
              type="password"
              autoComplete="off"
              value={apiKey}
              onChange={(e) => setApiKey(e.target.value)}
              data-testid="v2-guardrail-provider-key"
            />
          </Field>
        ) : (
          <Field label={t("v2.governance.guardrails.credentialArn")} required={!existing} hint={t("v2.governance.guardrails.credentialArnHint")}>
            <input className="v2-input mono" value={arn} onChange={(e) => setArn(e.target.value)} />
          </Field>
        )}
        <Field
          label={t("v2.governance.guardrails.url")}
          required={provider.url_required && !existing}
          hint={
            provider.default_url
              ? t("v2.governance.guardrails.urlDefault", { url: provider.default_url })
              : t("v2.governance.guardrails.urlRequired", { hint: provider.url_hint })
          }
        >
          <input
            className="v2-input mono"
            value={url}
            disabled={resetUrl}
            placeholder={provider.url_hint}
            onChange={(e) => setUrl(e.target.value)}
            data-testid="v2-guardrail-provider-url"
          />
        </Field>
        {existing && provider.default_url && (
          <label className="v2-check">
            <input type="checkbox" checked={resetUrl} onChange={(e) => setResetUrl(e.target.checked)} />
            {t("v2.governance.guardrails.resetUrl")}
          </label>
        )}
        {provider.redact_checks.length > 0 ? (
          <Alert>{t("v2.governance.guardrails.vendorRedact", { checks: provider.redact_checks.join(", ") })}</Alert>
        ) : (
          <Alert>{t("v2.governance.guardrails.vendorNoRedact")}</Alert>
        )}
        <Alert tone="warn">{t("v2.governance.guardrails.verifyNote")}</Alert>
        {rejected && (
          <Alert tone="error">
            <b>{t("v2.governance.guardrails.rejected")}</b> {(rejected.failure_reasons ?? []).join("; ")}{" "}
            {rejected.restored ? t("v2.governance.guardrails.restored") : t("v2.governance.guardrails.notRestored")}
          </Alert>
        )}
      </div>
    </Modal>
  );
}
