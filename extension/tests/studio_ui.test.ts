import { readFileSync } from "node:fs";
import { resolve } from "node:path";
import { describe, expect, it } from "vitest";

describe("studio.html switch controls", () => {
  it("uses sibling <input type=\"checkbox\"> + <span class=\"switch\"> for every visible toggle switch", () => {
    const html = readFileSync(resolve(__dirname, "../studio.html"), "utf8");
    const css = readFileSync(resolve(__dirname, "../src/studio/studio.css"), "utf8");

    // Ensure CSS relies on the sibling rule input:checked + .switch
    expect(css).toContain("input:checked + .switch");

    // Never wrap <input> inside <label class="switch"> or use an unstyled .switch-track
    expect(html).not.toMatch(/<label[^>]*class="[^"]*\bswitch\b(?!-)/);
    expect(html).not.toContain("switch-track");

    // Specifically verify the silent auto-update switch follows the valid sibling pattern
    expect(html).toMatch(
      /<label\s+class="set-row switch-row"\s+for="cfgAutoUpdateEnabled">[\s\S]*?<input\s+id="cfgAutoUpdateEnabled"\s+type="checkbox"\s*\/>\s*<span\s+class="switch"/
    );
  });
});

describe("studio.html profession & custom summary surfaces", () => {
  const html = readFileSync(resolve(__dirname, "../studio.html"), "utf8");
  const css = readFileSync(resolve(__dirname, "../src/studio/studio.css"), "utf8");

  it("exposes a top-bar profession chip, a settings entry and a non-blocking coachmark", () => {
    expect(html).toMatch(/<button id="btnProfession" class="prof-chip" type="button"[^>]*aria-haspopup="dialog"/);
    expect(html).toContain('id="btnOpenProfessionFromSettings"');
    // Coachmark is a passive status popover, never a modal dialog
    expect(html).toMatch(/<div id="professionCoachmark" class="coachmark hidden" role="status"/);
    expect(html).toContain('id="btnCoachmarkDismiss"');
  });

  it("profession modal follows the shared modal + switch DOM conventions", () => {
    expect(html).toMatch(/<div id="professionModal" class="modal hidden" role="dialog" aria-modal="true"/);
    expect(html).toContain('data-close="professionModal"');
    expect(html).toContain('role="radiogroup"');
    for (const id of ["profEnabledChk", "profAutoGenChk"]) {
      expect(html).toMatch(
        new RegExp(`<label class="switch-line[^"]*" for="${id}">[\\s\\S]*?<input id="${id}" type="checkbox"[^>]*/>\\s*<span class="switch"`)
      );
    }
    expect(html).toMatch(/<textarea id="tplPromptInput"[^>]*maxlength="4000"/);
    expect(html).toContain('id="btnTplReset"');
    // The profession modal must stack above the settings modal (Esc closes the top-most one)
    expect(html.indexOf('id="professionModal"')).toBeGreaterThan(html.indexOf('id="settingsModal"'));
  });

  it("summary panel keeps the original minutes and adds an accessible tab + pane", () => {
    expect(html).toContain('<h2 id="analysisTitle">会议纪要</h2>');
    expect(html).toMatch(/<div id="summaryTabs" class="summary-tabs hidden" role="tablist"/);
    expect(html).toMatch(/id="tabMinutes"[^>]*role="tab"[^>]*aria-selected="true"/);
    expect(html).toMatch(/id="tabCustom"[^>]*role="tab"[^>]*aria-selected="false"/);
    expect(html).toMatch(/<div id="customSummaryPane" class="custom-pane hidden" role="tabpanel"/);
    expect(html).toContain('id="analysisContent" class="analysis-content"');
    expect(html).toContain('id="btnCopyWechat"');
    for (const id of ["btnCopyCustom", "btnDlCustomMd", "btnDlCustomTxt", "btnRegenCustom"]) {
      expect(html).toContain(`id="${id}"`);
    }
    expect(css).toContain('.analysis-panel[data-pane="custom"] #analysisContent');
  });

  it("exposes Google AI Studio preset in ASR and AI settings", () => {
    expect(html).toContain('id="asrPresetsRow"');
    expect(html).toContain(
      'data-base="https://generativelanguage.googleapis.com/v1beta/openai/chat/completions"'
    );
    expect(html).toContain('data-base="https://generativelanguage.googleapis.com/v1beta/openai"');
  });

  it("element ids stay unique", () => {
    const ids = Array.from(html.matchAll(/\sid="([^"]+)"/g)).map((m) => m[1]);
    const dupes = ids.filter((id, i) => ids.indexOf(id) !== i);
    expect(dupes).toEqual([]);
  });
});
