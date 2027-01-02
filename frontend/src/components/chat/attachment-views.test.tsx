/** Which pages of a PDF the agent did not get, as the sent message and the history say it. */
import { renderToStaticMarkup } from "react-dom/server";
import { afterAll, beforeAll, describe, expect, it, vi } from "vitest";

import i18n from "../../i18n";
import type { ChatAttachmentMetadata } from "../../lib/api";
import { ChatHttpError, failureText, requestFailure, streamChat } from "../../lib/chat";
import { MessageAttachments } from "./AttachmentViews";
import { unreadPagesText } from "./attachments";

const pdf = (unread_pages?: ChatAttachmentMetadata["unread_pages"]): ChatAttachmentMetadata => ({
  name: "report.pdf", media_type: "application/pdf", size: 2048, delivery: "pdf_text",
  ...(unread_pages ? { pages: 50, unread_pages } : {}),
});
const text = (unread: NonNullable<ChatAttachmentMetadata["unread_pages"]>) => unreadPagesText(i18n.t, unread);
const odd = Array.from({ length: 25 }, (_, i) => i * 2 + 1);

beforeAll(() => vi.stubGlobal("document", { documentElement: {} }));
afterAll(() => vi.unstubAllGlobals());

describe("unread PDF pages", () => {
  it("names them in ranges, by what they are", async () => {
    await i18n.changeLanguage("zh-CN");
    expect(text({ image: [3, 4, 5, 6, 7, 12] }).short).toBe("智能体没读到：第 3–7、12 页（扫描件或图片）");
    expect(text({ image: [3, 4], no_text: [9] }).short)
      .toBe("智能体没读到：第 3–4 页（扫描件或图片）；第 9 页（没有可读文字）");
    await i18n.changeLanguage("en");
    expect(text({ image: [3, 4, 5, 6, 7, 12] }).short).toBe("Not read by the agent: pages 3–7, 12 (scans or images)");
    expect(text({ no_text: [9] }).short).toBe("Not read by the agent: page 9 (no readable text)");
  });

  it("stays short when there are many, and keeps the whole list one click away", async () => {
    await i18n.changeLanguage("zh-CN");
    const many = text({ image: odd });
    expect(many.short).toBe("智能体没读到：第 1、3、5、7 页等 25 页（扫描件或图片）");
    expect(many.full).toContain("47、49 页");
    await i18n.changeLanguage("en");
    expect(text({ image: odd }).short).toBe("Not read by the agent: 25 pages, such as 1, 3, 5, 7 (scans or images)");
    expect(text({ image: [1, 3, 5, 7] }).full).toBeNull();
    const html = renderToStaticMarkup(<MessageAttachments files={[pdf({ image: odd })]} />);
    expect(html).toContain('aria-expanded="false"');
  });

  it("says that only a little was read of a scan that carries some text", async () => {
    await i18n.changeLanguage("zh-CN");
    expect(text({ image: [4], mostly_image: [2, 3] }).short)
      .toBe("智能体没读到：第 4 页（扫描件或图片）；第 2–3 页的正文（主要是扫描件或图片，只读到少量文字）");
    await i18n.changeLanguage("en");
    expect(text({ mostly_image: [2] }).short)
      .toBe("Not read by the agent: most of page 2 (mostly a scan or an image; only a little text was read)");
  });

  it("stands out when no page was read in full", async () => {
    await i18n.changeLanguage("zh-CN");
    const all = { ...pdf({ mostly_image: [1, 2, 3] }), mostly_unread: true };
    const html = renderToStaticMarkup(<MessageAttachments files={[all]} />);
    expect(html).toContain("这份 PDF 没有一页完整读到");
    expect(html).toContain("第 1–3 页的正文");
    expect(html).toContain('data-all="true"');
    expect(renderToStaticMarkup(<MessageAttachments files={[pdf({ mostly_image: [1] })]} />)).not.toContain("data-all");
  });

  it("is part of the file it is about, and absent when every page was read", () => {
    const html = renderToStaticMarkup(<MessageAttachments files={[pdf({ image: [2] }), pdf(), pdf({ image: [], no_text: [] })]} />);
    expect(html).not.toContain("</span>0");
    expect(html.match(/data-testid="attachment-unread"/g)).toHaveLength(1);
    expect(html.indexOf("attachment-unread")).toBeLessThan(html.lastIndexOf("report.pdf"));
  });
});

describe("a PDF refused because others are being read", () => {
  it("says to send it again in a moment, and nothing of a busy service", async () => {
    await i18n.changeLanguage("zh-CN");
    vi.stubGlobal("fetch", async () => new Response(
      JSON.stringify({ code: "chat.attachment_pdf_caller_busy", message: "raw", detail: { retry_after_seconds: 5 } }),
      { status: 429, headers: { "Content-Type": "application/json" } },
    ));
    const err = await streamChat("a", { prompt: "", session_id: null }).catch((e: unknown) => e);
    expect(err).toBeInstanceOf(ChatHttpError);
    const failure = requestFailure(err, false);
    expect(failure).toMatchObject({ manual: true, auto: false });
    expect(failureText(i18n.t, failure)).toBe(i18n.t("apiErrors.chat.attachment_pdf_caller_busy"));
    expect(i18n.t("apiErrors.chat.attachment_pdf_busy")).toMatch(/过几秒/);
  });
});
