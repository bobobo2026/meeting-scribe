/**
 * Profession picker, editable summary templates and the dedicated "专属总结" tab.
 *
 * Owns every DOM node it creates/uses (chip, coachmark, profession modal, summary tabs,
 * custom summary pane) and only talks to the rest of the studio through `ProfessionUiContext`,
 * so the standard minutes rendering stays completely untouched.
 */

import { CustomSummaryInputError, generateCustomSummaryRemote } from "../shared/api";
import {
  customSummaryToPlainText,
  exportCustomSummaryMarkdown,
  normalizeSummaryContent,
  parseSummaryBlocks,
} from "../shared/customSummary";
import { sanitizeFilename } from "../shared/exporters";
import {
  addTemplate,
  canAddTemplate,
  extractTemplateSections,
  getActiveTemplate,
  getEnabledCustomTemplate,
  getPreset,
  getProfile,
  isTemplateModified,
  loadProfessionState,
  PROFESSION_PRESETS,
  professionLabel,
  professionShortLabel,
  PROMPT_MAX_CHARS,
  removeTemplate,
  resetTemplateToDefault,
  saveProfessionState,
  selectProfession,
  setActiveTemplate,
  setProfileEnabled,
  updateTemplate,
  type ProfessionId,
  type ProfessionState,
  type SummaryTemplate,
} from "../shared/professions";
import { telemetry } from "../shared/telemetry";
import type { AppSettings, CustomSummary, MeetingRecord } from "../shared/types";

export interface ProfessionUiContext {
  getMeeting(): MeetingRecord | null;
  getSettings(): AppSettings;
  persistMeeting(meeting: MeetingRecord): Promise<void>;
  setStatus(message: string, kind?: "info" | "error" | "success"): void;
  copyText(text: string): Promise<boolean>;
  saveTextExport(content: string, filename: string, mimeType: string): Promise<void>;
  isBusyRecording(): boolean;
}

export interface ProfessionUi {
  /** Re-sync chip, tabs and pane with the current meeting / view. Cheap; call freely. */
  refresh(): void;
  /** Kick off background generation right after a recording finished transcribing. */
  autoGenerateFor(meeting: MeetingRecord): void;
  hideCoachmark(): void;
  openModal(): void;
}

type Pane = "minutes" | "custom";

const ICONS: Record<ProfessionId, string> = {
  general:
    '<svg viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="1.8" stroke-linecap="round" stroke-linejoin="round"><rect x="3" y="7" width="18" height="13" rx="2.5"/><path d="M8.5 7V5.6A1.6 1.6 0 0 1 10.1 4h3.8a1.6 1.6 0 0 1 1.6 1.6V7"/><path d="M3 12.5h18"/></svg>',
  teacher:
    '<svg viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="1.8" stroke-linecap="round" stroke-linejoin="round"><path d="M2.5 9 12 4.5 21.5 9 12 13.5z"/><path d="M6.5 11.2v4.3c0 1.5 2.5 3.2 5.5 3.2s5.5-1.7 5.5-3.2v-4.3"/><path d="M21.5 9v5"/></svg>',
  product:
    '<svg viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="1.8" stroke-linecap="round" stroke-linejoin="round"><path d="m12 3.5 8.5 4.6L12 12.7 3.5 8.1z"/><path d="m3.5 12.2 8.5 4.6 8.5-4.6"/><path d="m3.5 16.2 8.5 4.6 8.5-4.6"/></svg>',
  sales:
    '<svg viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="1.8" stroke-linecap="round" stroke-linejoin="round"><path d="M3.5 17.5 9 12l4 4 7.5-8.5"/><path d="M15 7.5h5.5V13"/></svg>',
  custom:
    '<svg viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="1.8" stroke-linecap="round" stroke-linejoin="round"><path d="M12 20h8.5"/><path d="M16.2 4.3a2.1 2.1 0 0 1 3 3L7.5 19l-4 1 1-4z"/></svg>',
};

const SPARK_SVG =
  '<svg viewBox="0 0 24 24" fill="currentColor" aria-hidden="true"><path d="M12 2.5l2.2 5.6 5.8 2.1-5.8 2.2L12 18l-2.2-5.6L4 10.2l5.8-2.1z"/></svg>';
const CHECK_SVG =
  '<svg viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="3" stroke-linecap="round" stroke-linejoin="round" aria-hidden="true"><path d="m5 12.5 4.5 4.5L19 7.5"/></svg>';
const PLUS_SVG =
  '<svg viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2.2" stroke-linecap="round" aria-hidden="true"><path d="M12 5v14M5 12h14"/></svg>';
const ALERT_SVG =
  '<svg viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="1.9" stroke-linecap="round" stroke-linejoin="round" aria-hidden="true"><circle cx="12" cy="12" r="9"/><path d="M12 7.5v5.2"/><path d="M12 16.3h.01"/></svg>';

function esc(raw: string): string {
  return String(raw)
    .replace(/&/g, "&amp;")
    .replace(/</g, "&lt;")
    .replace(/>/g, "&gt;")
    .replace(/"/g, "&quot;")
    .replace(/'/g, "&#39;");
}

function el<T extends HTMLElement = HTMLElement>(id: string): T | null {
  return document.getElementById(id) as T | null;
}

function meetingKey(m: MeetingRecord): string {
  return m.nativeSessionId || m.id;
}

function jobKey(m: MeetingRecord, templateId: string): string {
  return `${meetingKey(m)}::${templateId}`;
}

function formatClock(iso: string): string {
  const d = new Date(iso);
  if (Number.isNaN(d.getTime())) return "";
  const pad = (n: number) => String(n).padStart(2, "0");
  return `${d.getMonth() + 1}月${d.getDate()}日 ${pad(d.getHours())}:${pad(d.getMinutes())}`;
}

function providerLabel(provider: string): string {
  if (provider.startsWith("cloud")) return "云端 AI 生成";
  if (provider.startsWith("llm:")) return "AI 生成";
  return "AI 生成";
}

export function renderSummaryBodyHtml(content: string): string {
  const parts: string[] = [];
  let listOpen = false;
  const closeList = () => {
    if (listOpen) {
      parts.push("</ul>");
      listOpen = false;
    }
  };
  for (const b of parseSummaryBlocks(content)) {
    if (b.type === "item") {
      if (!listOpen) {
        parts.push('<ul class="cs-list">');
        listOpen = true;
      }
      parts.push(
        `<li><span class="cs-li-marker">${esc(b.marker)}</span><span class="cs-li-text">${esc(b.text)}</span></li>`
      );
      continue;
    }
    closeList();
    if (b.type === "heading") parts.push(`<h4 class="cs-sec-title">${esc(b.text)}</h4>`);
    else if (b.type === "para") parts.push(`<p class="cs-para">${esc(b.text)}</p>`);
  }
  closeList();
  return parts.join("");
}

export async function initProfessionUi(ctx: ProfessionUiContext): Promise<ProfessionUi> {
  let state: ProfessionState = await loadProfessionState();
  let activePane: Pane = "minutes";
  let editingKey: string | null = null;
  let editDraft = "";
  let coachTimer: number | null = null;
  let savedHintTimer: number | null = null;
  let saveTimer: number | null = null;
  const inflight = new Map<string, Promise<void>>();
  const errors = new Map<string, { message: string; canRetry: boolean }>();
  const unread = new Set<string>();

  const panel = document.querySelector<HTMLElement>(".analysis-panel");

  // ------------------------------------------------------------------ persistence
  const persistState = (immediate = false) => {
    if (saveTimer !== null) window.clearTimeout(saveTimer);
    const run = () => {
      saveTimer = null;
      void saveProfessionState(state).then(() => flashSaved());
    };
    if (immediate) run();
    else saveTimer = window.setTimeout(run, 380);
  };

  const flashSaved = () => {
    const hint = el("profSavedHint");
    if (!hint || el("professionModal")?.classList.contains("hidden")) return;
    hint.innerHTML = `${CHECK_SVG}<span>已自动保存</span>`;
    hint.classList.add("show");
    if (savedHintTimer !== null) window.clearTimeout(savedHintTimer);
    savedHintTimer = window.setTimeout(() => hint.classList.remove("show"), 1600);
  };

  const commit = (next: ProfessionState, opts: { modal?: boolean; immediate?: boolean } = {}) => {
    state = next;
    persistState(opts.immediate);
    if (opts.modal !== false) renderModal();
    refresh();
  };

  // ------------------------------------------------------------------ main surface
  const currentTemplate = (): SummaryTemplate | null => getEnabledCustomTemplate(state);

  const currentSummary = (m: MeetingRecord | null, tpl: SummaryTemplate | null): CustomSummary | null => {
    if (!m || !tpl) return null;
    const s = m.customSummaries?.[tpl.id];
    return s && s.content.trim() ? s : null;
  };

  const placeGlider = () => {
    const tabs = el("summaryTabs");
    const glider = el("summaryTabsGlider");
    const active = tabs?.querySelector<HTMLElement>(".summary-tab.active");
    if (!tabs || !glider || !active || tabs.classList.contains("hidden")) return;
    glider.style.width = `${active.offsetWidth}px`;
    glider.style.transform = `translateX(${active.offsetLeft - 3}px)`;
  };

  const renderChip = () => {
    const id = state.professionId;
    const chip = el("btnProfession");
    if (chip) {
      chip.dataset.prof = id;
      chip.classList.toggle("is-set", state.onboarded);
      chip.title = `当前职业：${professionLabel(state)} · 点击切换职业或修改专属总结模板`;
    }
    const icon = el("profChipIcon");
    if (icon) icon.innerHTML = ICONS[id];
    const label = el("profChipLabel");
    if (label) label.textContent = professionShortLabel(state);

    const sIcon = el("settingsProfessionIcon");
    if (sIcon) {
      sIcon.innerHTML = ICONS[id];
      sIcon.dataset.prof = id;
    }
    const sVal = el("settingsProfessionValue");
    const tpl = currentTemplate();
    if (sVal) sVal.textContent = tpl ? `${professionShortLabel(state)} · ${tpl.name}` : professionLabel(state);
    const sHint = el("settingsProfessionHint");
    if (sHint) {
      sHint.textContent = tpl
        ? `每次录音后，总结区会多一栏「${tpl.name}」`
        : "选择职业后，总结区会多一栏为你定制的总结";
    }
  };

  const renderCoachmark = () => {
    const coach = el("professionCoachmark");
    if (!coach) return;
    const eligible = !state.onboarded && document.body.dataset.view === "idle" && !ctx.isBusyRecording();
    if (!eligible) {
      if (coachTimer !== null) {
        window.clearTimeout(coachTimer);
        coachTimer = null;
      }
      coach.classList.add("hidden");
      return;
    }
    if (coach.classList.contains("hidden") && coachTimer === null) {
      coachTimer = window.setTimeout(() => {
        coachTimer = null;
        if (!state.onboarded && document.body.dataset.view === "idle" && !ctx.isBusyRecording()) {
          coach.classList.remove("hidden");
        }
      }, 1100);
    }
  };

  const setPane = (pane: Pane) => {
    activePane = pane;
    refresh();
    if (pane === "custom") {
      const m = ctx.getMeeting();
      const tpl = currentTemplate();
      if (m && tpl) unread.delete(jobKey(m, tpl.id));
      refresh();
      el("customSummaryPane")?.scrollTo({ top: 0 });
    }
  };

  function refresh(): void {
    renderChip();
    renderCoachmark();

    const meeting = ctx.getMeeting();
    const tpl = currentTemplate();
    const show = Boolean(tpl && meeting && document.body.dataset.view === "meeting");
    if (!show) activePane = "minutes";

    const tabs = el("summaryTabs");
    const title = el("analysisTitle");
    const pane = el("customSummaryPane");
    const copyBtn = el<HTMLButtonElement>("btnCopyCustom");
    const menuGroup = el("customMenuGroup");
    tabs?.classList.toggle("hidden", !show);
    title?.classList.toggle("hidden", show);
    if (panel) {
      panel.dataset.pane = activePane;
      panel.classList.toggle("has-custom", show);
    }
    const onCustom = show && activePane === "custom";
    pane?.classList.toggle("hidden", !onCustom);
    copyBtn?.classList.toggle("hidden", !onCustom);
    menuGroup?.classList.toggle("hidden", !onCustom);

    if (!show || !meeting || !tpl) {
      if (pane) pane.innerHTML = "";
      return;
    }

    const preset = getPreset(state.professionId);
    const summary = currentSummary(meeting, tpl);
    const key = jobKey(meeting, tpl.id);
    const busy = inflight.has(key);

    // Tabs
    const tabMinutes = el("tabMinutes");
    const tabCustom = el("tabCustom");
    tabMinutes?.classList.toggle("active", activePane === "minutes");
    tabMinutes?.setAttribute("aria-selected", String(activePane === "minutes"));
    tabCustom?.classList.toggle("active", activePane === "custom");
    tabCustom?.setAttribute("aria-selected", String(activePane === "custom"));
    if (tabCustom) {
      tabCustom.dataset.prof = state.professionId;
      tabCustom.title = `${professionLabel(state)} · ${tpl.name}`;
    }
    const tabIcon = el("tabCustomIcon");
    if (tabIcon) tabIcon.innerHTML = busy ? '<span class="tab-spinner"></span>' : ICONS[state.professionId];
    const tabLabel = el("tabCustomLabel");
    if (tabLabel) tabLabel.textContent = tpl.name;
    el("tabCustomDot")?.classList.toggle("hidden", !unread.has(key) || activePane === "custom");
    requestAnimationFrame(placeGlider);

    // Tools
    const copyLabel = el("btnCopyCustomLabel");
    if (copyLabel && !copyBtn?.classList.contains("copied")) copyLabel.textContent = preset.copyLabel;
    if (copyBtn) copyBtn.disabled = !summary || editingKey === key;
    const menuLabel = el("customMenuLabel");
    if (menuLabel) menuLabel.textContent = tpl.name;
    for (const id of ["btnDlCustomMd", "btnDlCustomTxt"]) {
      const b = el<HTMLButtonElement>(id);
      if (b) b.disabled = !summary;
    }
    const regen = el<HTMLButtonElement>("btnRegenCustom");
    if (regen) {
      regen.disabled = busy || !meeting.segments.length;
      regen.textContent = summary ? `重新生成「${tpl.name}」` : `生成「${tpl.name}」`;
    }

    if (onCustom && pane) renderPane(pane, meeting, tpl, summary, busy, key);
  }

  const renderTemplateSwitch = (tpl: SummaryTemplate): string => {
    const profile = getProfile(state);
    if (profile.templates.length < 2) return "";
    return `<div class="cs-tpl-switch" role="tablist" aria-label="切换模板">${profile.templates
      .map(
        (t) =>
          `<button type="button" role="tab" class="cs-tpl-opt ${t.id === tpl.id ? "active" : ""}" aria-selected="${
            t.id === tpl.id
          }" data-act="switch-template" data-tpl="${esc(t.id)}">${esc(t.name)}</button>`
      )
      .join("")}</div>`;
  };

  function renderPane(
    pane: HTMLElement,
    meeting: MeetingRecord,
    tpl: SummaryTemplate,
    summary: CustomSummary | null,
    busy: boolean,
    key: string
  ): void {
    const prof = state.professionId;
    const sections = extractTemplateSections(tpl.prompt, 6);
    const switcher = renderTemplateSwitch(tpl);
    const err = errors.get(key);
    let body = "";

    if (busy) {
      body = `
        <article class="cs-doc is-loading" aria-busy="true">
          <header class="cs-doc-head">
            <span class="progress-spinner"></span>
            <div class="cs-doc-head-text">
              <div class="cs-doc-title">正在生成「${esc(tpl.name)}」</div>
              <div class="cs-doc-meta">AI 正在通读录音并按你的模板整理，通常 10~30 秒</div>
            </div>
          </header>
          <div class="cs-skeleton">
            ${(sections.length ? sections : ["", "", ""])
              .slice(0, 5)
              .map(
                (s) => `<div class="cs-sk-block">
                  ${s ? `<div class="cs-sk-title">${esc(s)}</div>` : '<span class="sk-line" style="width:28%"></span>'}
                  <span class="sk-line" style="width:92%"></span>
                  <span class="sk-line" style="width:76%"></span>
                </div>`
              )
              .join("")}
          </div>
        </article>`;
    } else if (summary && editingKey === key) {
      body = `
        <article class="cs-doc is-editing">
          <header class="cs-doc-head">
            <span class="cs-doc-icon" data-prof="${prof}">${ICONS[prof]}</span>
            <div class="cs-doc-head-text">
              <div class="cs-doc-title">${esc(meeting.title || summary.templateName || tpl.name)}</div>
              <div class="cs-doc-meta">编辑中 · 保存后复制与导出都会使用新内容</div>
            </div>
          </header>
          <textarea id="csEditor" class="cs-editor" spellcheck="false" aria-label="编辑专属总结">${esc(editDraft)}</textarea>
        </article>
        <div class="cs-actionbar">
          <span class="cs-actionbar-hint">⌘ / Ctrl + Enter 保存</span>
          <span class="spacer"></span>
          <button type="button" class="btn btn-ghost btn-sm" data-act="cancel-edit">取消</button>
          <button type="button" class="btn btn-primary btn-sm" data-act="save-edit">保存</button>
        </div>`;
    } else if (summary) {
      const stale = summary.templateName && summary.templateName !== tpl.name;
      body = `
        <article class="cs-doc">
          <header class="cs-doc-head">
            <span class="cs-doc-icon" data-prof="${prof}">${ICONS[prof]}</span>
            <div class="cs-doc-head-text">
              <div class="cs-doc-title">${esc(meeting.title || tpl.name)}</div>
              <div class="cs-doc-meta">${esc(tpl.name)} · ${esc(providerLabel(summary.provider))} · ${esc(formatClock(summary.updatedAt))}${
                summary.edited ? '<span class="cs-edited">已手动编辑</span>' : ""
              }${stale ? '<span class="cs-edited">模板已改名</span>' : ""}</div>
            </div>
          </header>
          <div class="cs-doc-body">${renderSummaryBodyHtml(summary.content)}</div>
        </article>
        ${
          err
            ? `<div class="cs-inline-error" role="alert">${ALERT_SVG}<span>重新生成失败：${esc(err.message)}</span></div>`
            : ""
        }
        <div class="cs-actionbar">
          <button type="button" class="btn btn-ghost btn-sm" data-act="edit">编辑</button>
          <button type="button" class="btn btn-ghost btn-sm" data-act="generate">重新生成</button>
          <span class="spacer"></span>
          <button type="button" class="cs-link" data-act="edit-template">调整模板</button>
        </div>`;
    } else if (err) {
      body = `
        <div class="cs-state cs-state-error" role="alert">
          <div class="cs-state-icon is-error">${ALERT_SVG}</div>
          <div class="cs-state-title">这次没有生成成功</div>
          <div class="cs-state-desc">${esc(err.message)}</div>
          <div class="cs-state-actions">
            <button type="button" class="btn btn-ghost" data-act="edit-template">调整模板</button>
            ${err.canRetry ? '<button type="button" class="btn btn-primary" data-act="generate">重试</button>' : ""}
          </div>
        </div>`;
    } else if (!meeting.segments.length) {
      body = `
        <div class="cs-state">
          <div class="cs-state-icon" data-prof="${prof}">${ICONS[prof]}</div>
          <div class="cs-state-title">这场录音还没有逐字稿</div>
          <div class="cs-state-desc">有了逐字稿之后，就能按「${esc(tpl.name)}」模板一键生成。</div>
        </div>`;
    } else {
      body = `
        <div class="cs-state">
          <div class="cs-state-icon" data-prof="${prof}">${ICONS[prof]}</div>
          <div class="cs-state-title">生成「${esc(tpl.name)}」</div>
          <div class="cs-state-desc">${
            prof === "teacher"
              ? "按你的模板，从这节课的录音里整理出以下内容，生成后可直接复制发给家长。"
              : "按你的模板，从这段录音里整理出以下内容，生成后可一键复制。"
          }</div>
          ${
            sections.length
              ? `<div class="cs-chips">${sections.map((s) => `<span class="cs-chip">${esc(s)}</span>`).join("")}</div>`
              : ""
          }
          <div class="cs-state-actions">
            <button type="button" class="btn btn-ghost" data-act="edit-template">查看模板</button>
            <button type="button" class="btn btn-primary" data-act="generate">${SPARK_SVG}一键生成</button>
          </div>
          <div class="cs-state-foot">不会改动左侧的标准会议纪要</div>
        </div>`;
    }

    pane.innerHTML = `${switcher}${body}`;
    if (editingKey === key) {
      const editor = pane.querySelector<HTMLTextAreaElement>("#csEditor");
      if (editor) {
        const fit = () => {
          editor.style.height = "auto";
          editor.style.height = `${Math.max(220, editor.scrollHeight + 2)}px`;
        };
        editor.addEventListener("input", () => {
          editDraft = editor.value;
          fit();
        });
        editor.addEventListener("keydown", (e) => {
          if (e.key === "Enter" && (e.metaKey || e.ctrlKey)) {
            e.preventDefault();
            void saveEdit();
          }
          if (e.key === "Escape") {
            e.stopPropagation();
            editingKey = null;
            refresh();
          }
        });
        requestAnimationFrame(() => {
          fit();
          if (document.activeElement !== editor) editor.focus();
        });
      }
    }
  }

  // ------------------------------------------------------------------ generation
  const generate = (meeting: MeetingRecord, tpl: SummaryTemplate, trigger: "auto" | "manual") => {
    const key = jobKey(meeting, tpl.id);
    if (inflight.has(key)) return;
    errors.delete(key);
    const profession = state.professionId;
    const job = (async () => {
      try {
        const res = await generateCustomSummaryRemote(meeting, { name: tpl.name, prompt: tpl.prompt }, ctx.getSettings());
        const cur = ctx.getMeeting();
        const target = cur && meetingKey(cur) === meetingKey(meeting) ? cur : meeting;
        const now = new Date().toISOString();
        const prev = target.customSummaries?.[tpl.id];
        target.customSummaries = {
          ...(target.customSummaries || {}),
          [tpl.id]: {
            templateId: tpl.id,
            templateName: tpl.name,
            professionId: profession,
            content: res.content,
            provider: res.provider,
            createdAt: prev?.createdAt || now,
            updatedAt: now,
            edited: false,
          },
        };
        await ctx.persistMeeting(target);
        telemetry.track("custom_summary_generated", { profession, success: true });
        const viewing = ctx.getMeeting() === target && activePane === "custom";
        if (!viewing) unread.add(key);
        ctx.setStatus(
          viewing
            ? `「${tpl.name}」已生成，可直接复制使用。`
            : `「${tpl.name}」已生成，点击总结区的「${tpl.name}」查看。`,
          "success"
        );
      } catch (err) {
        const message = err instanceof Error ? err.message : String(err);
        errors.set(key, { message, canRetry: !(err instanceof CustomSummaryInputError) });
        telemetry.track("custom_summary_generated", { profession, success: false });
        if (trigger === "manual") ctx.setStatus(`生成失败：${message}`, "error");
      } finally {
        inflight.delete(key);
        refresh();
      }
    })();
    inflight.set(key, job);
    refresh();
  };

  const saveEdit = async () => {
    const meeting = ctx.getMeeting();
    const tpl = currentTemplate();
    if (!meeting || !tpl) return;
    const prev = meeting.customSummaries?.[tpl.id];
    const content = normalizeSummaryContent(editDraft);
    if (!prev) return;
    if (!content) {
      ctx.setStatus("内容不能为空。", "error");
      return;
    }
    meeting.customSummaries = {
      ...(meeting.customSummaries || {}),
      [tpl.id]: { ...prev, content, edited: content !== prev.content || prev.edited, updatedAt: new Date().toISOString() },
    };
    editingKey = null;
    await ctx.persistMeeting(meeting);
    refresh();
    ctx.setStatus("已保存修改。", "success");
  };

  const copyCurrent = async () => {
    const meeting = ctx.getMeeting();
    const tpl = currentTemplate();
    const summary = currentSummary(meeting, tpl);
    const btn = el<HTMLButtonElement>("btnCopyCustom");
    if (!summary || !btn || !tpl) return;
    const ok = await ctx.copyText(customSummaryToPlainText(summary));
    if (!ok) {
      ctx.setStatus("复制失败，请手动选中复制。", "error");
      return;
    }
    telemetry.track("export_clicked", { format: "wechat_custom" });
    const label = el("btnCopyCustomLabel");
    btn.classList.add("copied");
    if (label) label.textContent = "已复制";
    ctx.setStatus(
      state.professionId === "teacher" ? "已复制，打开微信粘贴发给家长即可。" : `已复制「${tpl.name}」，可直接粘贴发送。`,
      "success"
    );
    window.setTimeout(() => {
      btn.classList.remove("copied");
      refresh();
    }, 1800);
  };

  const exportCurrent = (format: "md" | "txt") => {
    const meeting = ctx.getMeeting();
    const tpl = currentTemplate();
    const summary = currentSummary(meeting, tpl);
    if (!meeting || !summary || !tpl) return;
    telemetry.track("export_clicked", { format: format === "md" ? "custom_md" : "custom_txt" });
    const base = `${sanitizeFilename(meeting.title)}_${sanitizeFilename(tpl.name)}`;
    if (format === "md") {
      void ctx.saveTextExport(exportCustomSummaryMarkdown(meeting, summary), `${base}.md`, "text/markdown;charset=utf-8");
    } else {
      void ctx.saveTextExport(customSummaryToPlainText(summary), `${base}.txt`, "text/plain;charset=utf-8");
    }
  };

  // ------------------------------------------------------------------ modal
  const modal = el("professionModal");

  const modalTemplate = (): SummaryTemplate => getActiveTemplate(state);

  function renderTemplateMeta(): void {
    const tpl = modalTemplate();
    const prof = state.professionId;
    const count = el("tplCharCount");
    const promptLen = (el<HTMLTextAreaElement>("tplPromptInput")?.value ?? tpl.prompt).length;
    if (count) {
      count.textContent = `${promptLen} / ${PROMPT_MAX_CHARS}`;
      count.classList.toggle("warn", promptLen > PROMPT_MAX_CHARS * 0.9);
    }
    const modified = tpl.builtin && isTemplateModified(prof, tpl);
    el("tplModifiedBadge")?.classList.toggle("hidden", !modified);
    const reset = el<HTMLButtonElement>("btnTplReset");
    if (reset) {
      reset.classList.toggle("hidden", !tpl.builtin);
      reset.disabled = !modified;
    }
    el("btnTplDelete")?.classList.toggle("hidden", tpl.builtin);
    const sections = extractTemplateSections(tpl.prompt);
    const secEl = el("tplSections");
    if (secEl) {
      secEl.innerHTML = sections.length
        ? `<span class="tpl-sections-label">将生成</span>${sections
            .map((s) => `<span class="cs-chip">${esc(s)}</span>`)
            .join("")}`
        : '<span class="tpl-sections-label">小提示：用【】写出小标题，生成的总结会更整齐</span>';
    }
    // Keep tab names in sync while typing
    document.querySelectorAll<HTMLElement>("#profTemplateTabs .tpl-tab").forEach((tab) => {
      const t = getProfile(state).templates.find((x) => x.id === tab.dataset.tpl);
      const nameEl = tab.querySelector(".tpl-tab-name");
      if (t && nameEl) nameEl.textContent = t.name || "未命名模板";
      tab.classList.toggle("is-modified", Boolean(t && t.builtin && isTemplateModified(prof, t)));
    });
  }

  function renderModal(): void {
    if (!modal) return;
    const prof = state.professionId;
    const grid = el("professionGrid");
    if (grid) {
      grid.innerHTML = PROFESSION_PRESETS.map((p) => {
        const selected = p.id === prof;
        const title = p.id === "custom" && state.customLabel ? state.customLabel : p.label;
        return `<button type="button" class="prof-option ${selected ? "selected" : ""}" role="radio" aria-checked="${selected}" data-prof="${p.id}" tabindex="${selected ? 0 : -1}">
          <span class="prof-option-icon">${ICONS[p.id]}</span>
          <span class="prof-option-title">${esc(title)}</span>
          <span class="prof-option-desc">${esc(p.tagline)}</span>
          <span class="prof-option-check">${CHECK_SVG}</span>
        </button>`;
      }).join("");
    }
    el("profCustomLabelRow")?.classList.toggle("hidden", prof !== "custom");
    const customInput = el<HTMLInputElement>("profCustomLabelInput");
    if (customInput && document.activeElement !== customInput) customInput.value = state.customLabel;

    const profile = getProfile(state);
    const enabled = el<HTMLInputElement>("profEnabledChk");
    if (enabled) enabled.checked = profile.enabled;
    el("profTemplateArea")?.classList.toggle("is-disabled", !profile.enabled);

    const tabs = el("profTemplateTabs");
    const tpl = modalTemplate();
    if (tabs) {
      tabs.innerHTML =
        profile.templates
          .map(
            (t) =>
              `<button type="button" role="tab" class="tpl-tab ${t.id === tpl.id ? "active" : ""}" aria-selected="${
                t.id === tpl.id
              }" data-tpl="${esc(t.id)}"><span class="tpl-tab-name">${esc(t.name || "未命名模板")}</span><span class="tpl-tab-mod" title="已修改"></span></button>`
          )
          .join("") +
        (canAddTemplate(state, prof)
          ? `<button type="button" class="tpl-tab tpl-tab-add" data-act="add-template" title="基于当前模板新建一份">${PLUS_SVG}<span>新建模板</span></button>`
          : "");
    }
    const nameInput = el<HTMLInputElement>("tplNameInput");
    if (nameInput && (document.activeElement !== nameInput || nameInput.dataset.tpl !== tpl.id)) {
      nameInput.value = tpl.name;
      nameInput.dataset.tpl = tpl.id;
    }
    const promptInput = el<HTMLTextAreaElement>("tplPromptInput");
    if (promptInput && (document.activeElement !== promptInput || promptInput.dataset.tpl !== tpl.id)) {
      promptInput.value = tpl.prompt;
      promptInput.dataset.tpl = tpl.id;
      promptInput.scrollTop = 0;
    }
    const auto = el<HTMLInputElement>("profAutoGenChk");
    if (auto) auto.checked = state.autoGenerate;
    renderTemplateMeta();
  }

  const openModal = () => {
    hideCoachmark();
    renderModal();
    const hint = el("profSavedHint");
    hint?.classList.remove("show");
    modal?.classList.remove("hidden");
    requestAnimationFrame(() => modal?.querySelector<HTMLElement>(".prof-option.selected")?.focus({ preventScroll: true }));
  };

  const closeModal = () => {
    if (saveTimer !== null) persistState(true);
    modal?.classList.add("hidden");
    refresh();
  };

  function hideCoachmark(): void {
    if (coachTimer !== null) {
      window.clearTimeout(coachTimer);
      coachTimer = null;
    }
    el("professionCoachmark")?.classList.add("hidden");
  }

  const chooseProfession = (id: ProfessionId) => {
    if (id === state.professionId && state.onboarded) return;
    const changed = id !== state.professionId;
    commit(selectProfession(state, id), { immediate: true });
    if (changed) {
      telemetry.track("profession_selected", { profession: id });
      editingKey = null;
    }
    if (id === "custom") {
      requestAnimationFrame(() => {
        const input = el<HTMLInputElement>("profCustomLabelInput");
        if (input && !input.value) input.focus();
      });
    }
  };

  // ------------------------------------------------------------------ wiring
  el("btnProfession")?.addEventListener("click", openModal);
  el("btnOpenProfessionFromSettings")?.addEventListener("click", openModal);
  el("btnCoachmarkOpen")?.addEventListener("click", openModal);
  el("btnCoachmarkDismiss")?.addEventListener("click", () => {
    state = { ...state, onboarded: true };
    persistState(true);
    hideCoachmark();
    renderChip();
  });
  el("btnProfessionDone")?.addEventListener("click", closeModal);
  el("btnEditTemplateMenu")?.addEventListener("click", openModal);

  el("professionGrid")?.addEventListener("click", (e) => {
    const btn = (e.target as HTMLElement).closest<HTMLElement>(".prof-option");
    if (btn?.dataset.prof) chooseProfession(btn.dataset.prof as ProfessionId);
  });
  el("professionGrid")?.addEventListener("keydown", (e) => {
    const keys = ["ArrowRight", "ArrowDown", "ArrowLeft", "ArrowUp"];
    if (!keys.includes(e.key)) return;
    e.preventDefault();
    const ids = PROFESSION_PRESETS.map((p) => p.id);
    const idx = ids.indexOf(state.professionId);
    const delta = e.key === "ArrowRight" || e.key === "ArrowDown" ? 1 : -1;
    const next = ids[(idx + delta + ids.length) % ids.length];
    chooseProfession(next);
    requestAnimationFrame(() => el("professionGrid")?.querySelector<HTMLElement>(".prof-option.selected")?.focus());
  });

  el("profCustomLabelInput")?.addEventListener("input", (e) => {
    const value = (e.target as HTMLInputElement).value.trim().slice(0, 12);
    state = { ...state, customLabel: value };
    persistState();
    const title = el("professionGrid")?.querySelector<HTMLElement>('[data-prof="custom"] .prof-option-title');
    if (title) title.textContent = value || getPreset("custom").label;
    refresh();
  });

  el("profEnabledChk")?.addEventListener("change", (e) => {
    commit(setProfileEnabled(state, state.professionId, (e.target as HTMLInputElement).checked), { immediate: true });
  });
  el("profAutoGenChk")?.addEventListener("change", (e) => {
    state = { ...state, autoGenerate: (e.target as HTMLInputElement).checked };
    persistState(true);
  });

  el("profTemplateTabs")?.addEventListener("click", (e) => {
    const target = (e.target as HTMLElement).closest<HTMLElement>(".tpl-tab");
    if (!target) return;
    if (target.dataset.act === "add-template") {
      const res = addTemplate(state, state.professionId);
      if (res.template) {
        commit(res.state, { immediate: true });
        requestAnimationFrame(() => {
          const name = el<HTMLInputElement>("tplNameInput");
          name?.focus();
          name?.select();
        });
      }
      return;
    }
    if (target.dataset.tpl) commit(setActiveTemplate(state, state.professionId, target.dataset.tpl), { immediate: true });
  });

  el("tplNameInput")?.addEventListener("input", (e) => {
    const tpl = modalTemplate();
    state = updateTemplate(state, state.professionId, tpl.id, { name: (e.target as HTMLInputElement).value });
    persistState();
    renderTemplateMeta();
    refresh();
  });
  el("tplNameInput")?.addEventListener("blur", (e) => {
    const input = e.target as HTMLInputElement;
    if (!input.value.trim()) {
      const tpl = modalTemplate();
      const fallback = tpl.builtin ? getPreset(state.professionId).templates.find((t) => t.id === tpl.id)?.name : "";
      commit(updateTemplate(state, state.professionId, tpl.id, { name: fallback || "未命名模板" }), { immediate: true });
    }
  });
  el("tplPromptInput")?.addEventListener("input", (e) => {
    const tpl = modalTemplate();
    state = updateTemplate(state, state.professionId, tpl.id, { prompt: (e.target as HTMLTextAreaElement).value });
    persistState();
    renderTemplateMeta();
  });
  el("btnTplReset")?.addEventListener("click", () => {
    const tpl = modalTemplate();
    commit(resetTemplateToDefault(state, state.professionId, tpl.id), { immediate: true });
    const input = el<HTMLTextAreaElement>("tplPromptInput");
    if (input) {
      input.value = modalTemplate().prompt;
      input.classList.remove("flash");
      void input.offsetWidth;
      input.classList.add("flash");
    }
    const name = el<HTMLInputElement>("tplNameInput");
    if (name) name.value = modalTemplate().name;
    renderTemplateMeta();
  });
  el("btnTplDelete")?.addEventListener("click", () => {
    const tpl = modalTemplate();
    if (tpl.builtin) return;
    const confirmed = window.confirm(`删除模板「${tpl.name}」？已经生成的总结会保留在对应的会议记录里。`);
    if (!confirmed) return;
    commit(removeTemplate(state, state.professionId, tpl.id), { immediate: true });
  });

  // Summary tabs
  el("tabMinutes")?.addEventListener("click", () => setPane("minutes"));
  el("tabCustom")?.addEventListener("click", () => setPane("custom"));
  el("summaryTabs")?.addEventListener("keydown", (e) => {
    if (e.key !== "ArrowLeft" && e.key !== "ArrowRight") return;
    e.preventDefault();
    const next: Pane = activePane === "minutes" ? "custom" : "minutes";
    setPane(next);
    el(next === "minutes" ? "tabMinutes" : "tabCustom")?.focus();
  });
  window.addEventListener("resize", () => requestAnimationFrame(placeGlider));

  // Pane actions (event delegation)
  el("customSummaryPane")?.addEventListener("click", (e) => {
    const btn = (e.target as HTMLElement).closest<HTMLElement>("[data-act]");
    if (!btn) return;
    const meeting = ctx.getMeeting();
    const tpl = currentTemplate();
    if (!meeting || !tpl) return;
    const act = btn.dataset.act;
    if (act === "generate") generate(meeting, tpl, "manual");
    else if (act === "edit-template") openModal();
    else if (act === "switch-template" && btn.dataset.tpl) {
      editingKey = null;
      commit(setActiveTemplate(state, state.professionId, btn.dataset.tpl), { immediate: true, modal: false });
      unread.delete(jobKey(meeting, btn.dataset.tpl));
    } else if (act === "edit") {
      const summary = currentSummary(meeting, tpl);
      if (!summary) return;
      editingKey = jobKey(meeting, tpl.id);
      editDraft = summary.content;
      refresh();
    } else if (act === "cancel-edit") {
      editingKey = null;
      refresh();
    } else if (act === "save-edit") {
      void saveEdit();
    }
  });

  el("btnCopyCustom")?.addEventListener("click", () => void copyCurrent());
  el("btnDlCustomMd")?.addEventListener("click", () => exportCurrent("md"));
  el("btnDlCustomTxt")?.addEventListener("click", () => exportCurrent("txt"));
  el("btnRegenCustom")?.addEventListener("click", () => {
    const meeting = ctx.getMeeting();
    const tpl = currentTemplate();
    if (meeting && tpl) generate(meeting, tpl, "manual");
  });

  // Observe view changes (idle / recording / meeting) so the coachmark and tabs never get stale
  new MutationObserver(() => refresh()).observe(document.body, { attributes: true, attributeFilter: ["data-view"] });

  refresh();

  return {
    refresh,
    hideCoachmark,
    openModal,
    autoGenerateFor(meeting: MeetingRecord) {
      const tpl = currentTemplate();
      if (!tpl || !state.autoGenerate || !meeting.segments.length) return;
      if (currentSummary(meeting, tpl)) return;
      generate(meeting, tpl, "auto");
    },
  };
}
