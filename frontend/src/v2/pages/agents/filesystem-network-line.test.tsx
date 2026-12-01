import { renderToStaticMarkup } from "react-dom/server";
import { beforeAll, describe, expect, it, vi } from "vitest";

import i18n from "../../../i18n";
import { emptyAgentForm } from "../../../lib/agent-spec";

vi.mock("../../../auth/auth-context", () => ({ useAuth: () => ({ isAdmin: false }) }));

const { FilesystemCard } = await import("./MethodSections");

beforeAll(async () => {
  vi.stubGlobal("document", { documentElement: {} });
  await i18n.changeLanguage("en");
});

describe("FilesystemCard network line", () => {
  it("does not reuse the network card's profile-picker test id", () => {
    // the network card's <Select> owns v2-agent-network-profile; a second element with
    // the same id made selectors (and the workshop capture's highlight) match both
    const form = { ...emptyAgentForm("zip_runtime"), networkProfileId: "np-1", networkVpc: true };
    const html = renderToStaticMarkup(
      <FilesystemCard form={form} set={() => undefined} touched={false} network={false} />,
    );
    expect(html).toContain('data-testid="v2-agent-fs-network-profile"');
    expect(html).not.toContain('data-testid="v2-agent-network-profile"');
  });
});

describe("FilesystemCard session storage and output folder toggles", () => {
  const render = (form: ReturnType<typeof emptyAgentForm>) =>
    renderToStaticMarkup(<FilesystemCard form={form} set={() => undefined} touched={true} network={false} />);
  const checkbox = (html: string, id: string) => html.match(new RegExp(`<input[^>]*data-testid="${id}"[^>]*>`))?.[0] ?? "";

  it("has two independent checkboxes: session storage on, the folder off by default", () => {
    const html = render(emptyAgentForm("zip_runtime"));
    expect(checkbox(html, "v2-agent-fs-session")).toContain("checked");
    expect(checkbox(html, "v2-agent-fs-outputs")).not.toContain("checked");
    expect(html).toContain('data-testid="v2-agent-fs-session-mount"');
    expect(html).not.toContain('data-testid="v2-agent-fs-outputs-mount"');
    expect(html).toContain("survives stop/resume");
    expect(html).toContain("whole files only");
  });

  it("shows both mount paths when both are on, with no conflict message", () => {
    const html = render({ ...emptyAgentForm("zip_runtime"), outputsFs: true });
    expect(checkbox(html, "v2-agent-fs-session")).toContain("checked");
    expect(checkbox(html, "v2-agent-fs-outputs")).toContain("checked");
    expect(html).toContain('data-testid="v2-agent-fs-session-mount"');
    expect(html).toContain('data-testid="v2-agent-fs-outputs-mount"');
    expect(html).not.toContain("v2-agent-fs-both");
  });

  it("leaves the output folder out for the Harness", () => {
    const html = render(emptyAgentForm("harness"));
    expect(html).toContain('data-testid="v2-agent-fs-session"');
    expect(html).not.toContain('data-testid="v2-agent-fs-outputs"');
  });

  it("flags the folder on a V1 Runtime", () => {
    const form = emptyAgentForm("zip_runtime");
    const v1 = render({ ...form, outputsFs: true, runtimeConfig: { ...form.runtimeConfig!, platform_version: "V1" } });
    expect(v1).toContain('data-testid="v2-agent-fs-outputs-v2"');
    expect(render({ ...form, outputsFs: true })).not.toContain("v2-agent-fs-outputs-v2");
  });
});

describe("FilesystemCard mount route (endpoint vs VPC mounts)", () => {
  const s3 = [{ arn: "arn:aws:s3files:us-west-2:111122223333:file-system/fs-1/access-point/fsap-1", path: "/mnt/data" }];
  const render = (form: ReturnType<typeof emptyAgentForm>) =>
    renderToStaticMarkup(<FilesystemCard form={form} set={() => undefined} touched={false} network={false} />);

  it("labels an S3 Files / EFS mount of a PUBLIC V2 agent an endpoint mount, no profile asked", () => {
    const html = render({ ...emptyAgentForm("zip_runtime"), s3Mounts: s3 });
    expect(html).toContain('data-testid="v2-agent-fs-route-endpoint"');
    expect(html).toContain("Endpoint mount");
    expect(html).not.toContain("v2-agent-fs-needs-profile");
  });

  it("labels it a VPC mount with a network profile", () => {
    const html = render({ ...emptyAgentForm("zip_runtime"), s3Mounts: s3, networkProfileId: "np-1", networkVpc: true });
    expect(html).toContain('data-testid="v2-agent-fs-route-vpc"');
    expect(html).toContain("VPC mount");
  });

  it("asks for V2 or a profile on a V1 Runtime", () => {
    const form = emptyAgentForm("zip_runtime");
    const html = render({ ...form, s3Mounts: s3, runtimeConfig: { ...form.runtimeConfig!, platform_version: "V1" } });
    expect(html).toContain('data-testid="v2-agent-fs-needs-profile"');
    expect(html).toContain("need Runtime platform V2");
    expect(html).not.toContain("v2-agent-fs-route-");
  });
});

describe("nfsMountRows (agent detail)", async () => {
  const { nfsMountRows } = await import("./MountsCard");
  const storage = {
    agent_id: "a1", version: "1", session_storage: "/mnt/workspace", nfs_route: "endpoint" as const,
    mounts: [
      { storage_id: "lake", mount_path: "/mnt/lake", mode: "ro" as const, missing: false,
        entry: { name: "Lake", kind: "s3files" as const, status: "ok" as const, max_mode: "rw" as const,
                 data_class: "reference" as const, archived: false, checked_at: null, blocking: 0, warnings: 0 } },
      { storage_id: "reports", mount_path: "/mnt/reports", mode: "rw" as const, missing: false,
        entry: { name: "Reports", kind: "s3bucket" as const, status: "ok" as const, max_mode: "rw" as const,
                 data_class: "reference" as const, archived: false, checked_at: null, blocking: 0, warnings: 0 } },
    ],
    inline: [{ kind: "efs" as const, access_point_arn: "arn:aws:elasticfilesystem:us-west-2:1:access-point/fsap-1", mount_path: "/mnt/tools", mode: "rw" as const }],
  };

  it("lists the S3 Files / EFS mounts with the agent's route, not the bucket mount", () => {
    expect(nfsMountRows(storage, "inline")).toEqual([
      { path: "/mnt/lake", storage: "Lake · S3 Files", mode: "ro", route: "endpoint" },
      { path: "/mnt/tools", storage: "EFS · inline", mode: "rw", route: "endpoint" },
    ]);
    expect(nfsMountRows({ ...storage, nfs_route: "vpc" }, "inline").every((r) => r.route === "vpc")).toBe(true);
    // an older backend says nothing about the route: no card
    expect(nfsMountRows({ ...storage, nfs_route: undefined }, "inline")).toEqual([]);
  });
});
