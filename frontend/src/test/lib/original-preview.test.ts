import { describe, expect, it } from "vitest";

import { previewKind, sanitizeDocx } from "@/lib/original-preview";

describe("previewKind", () => {
  it("picks a renderer by media type, else by extension", () => {
    expect(previewKind("image/svg+xml", "logo.svg")).toBe("media");
    expect(previewKind("video/mp4", null)).toBe("media");
    expect(previewKind("application/pdf", "report")).toBe("pdf");
    expect(previewKind(null, "notes.DOCX")).toBe("docx");
    expect(previewKind("application/octet-stream", "table.xlsx")).toBe("xlsx");
  });

  it("leaves other files without a preview", () => {
    expect(previewKind("text/markdown", "notes.md")).toBeNull();
    expect(previewKind(null, "slides.pptx")).toBeNull();
    expect(previewKind(null, null)).toBeNull();
  });
});

describe("sanitizeDocx", () => {
  it("keeps what mammoth emits and drops everything else", async () => {
    const html = await sanitizeDocx(
      '<h1 id="x">T</h1><p style="color:red" onclick="a()">a <a href="https://e.org/">l</a>' +
        '<a href="javascript:alert(1)">j</a></p><img src="data:image/png;base64,AAAA" alt="i">' +
        '<table><tr><td colspan="2" data-x="1">c</td></tr></table><form><input></form><script>a()</script>',
    );

    expect(html).toContain("<h1>T</h1>");
    expect(html).toContain(
      '<a href="https://e.org/" target="_blank" rel="noopener noreferrer">l</a>',
    );
    expect(html).toContain('<img src="data:image/png;base64,AAAA" alt="i">');
    expect(html).toContain('<td colspan="2">c</td>');
    expect(html).not.toMatch(/javascript|style|onclick|<form|<input|<script|data-x/);
  });
});
