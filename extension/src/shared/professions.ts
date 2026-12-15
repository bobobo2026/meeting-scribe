/**
 * Profession presets & user-editable summary prompt templates.
 *
 * A user picks a profession (e.g. 教师). Each profession owns one or more prompt
 * templates (e.g. 「家长课后反馈」) that the user can freely rewrite, reset, add or
 * remove. When a profession profile is enabled, the studio shows an extra
 * "专属总结" tab next to the standard minutes and generates a summary with the
 * active template. Everything here is pure & synchronous except load/save.
 */

export type ProfessionId = "general" | "teacher" | "product" | "sales" | "custom";

export const PROFESSION_IDS: ProfessionId[] = ["general", "teacher", "product", "sales", "custom"];

export const PROMPT_MAX_CHARS = 4000;
export const TEMPLATE_NAME_MAX_CHARS = 24;
export const CUSTOM_LABEL_MAX_CHARS = 12;
export const MAX_TEMPLATES_PER_PROFESSION = 8;

export interface SummaryTemplate {
  id: string;
  name: string;
  prompt: string;
  /** Built-in templates can be reset to default but never deleted. */
  builtin: boolean;
}

export interface ProfessionPreset {
  id: ProfessionId;
  label: string;
  /** One-line value proposition shown on the selection card. */
  tagline: string;
  /** Short verb used on the primary copy button, e.g. 「复制发家长」. */
  copyLabel: string;
  /** Whether the dedicated summary tab is on by default for this profession. */
  defaultEnabled: boolean;
  templates: SummaryTemplate[];
}

export interface ProfessionProfile {
  enabled: boolean;
  activeTemplateId: string;
  templates: SummaryTemplate[];
}

export interface ProfessionState {
  v: 1;
  professionId: ProfessionId;
  /** True once the user picked a profession or dismissed the light onboarding hint. */
  onboarded: boolean;
  /** Generate the dedicated summary automatically right after a recording is transcribed. */
  autoGenerate: boolean;
  /** Display name for the 「自定义职业」 option, e.g. 「律师」. */
  customLabel: string;
  profiles: Partial<Record<ProfessionId, ProfessionProfile>>;
}

// ---------------------------------------------------------------------------
// Built-in prompt templates
// ---------------------------------------------------------------------------

export const TEACHER_PARENT_FEEDBACK_PROMPT = `请根据这节课的录音，以老师的口吻写一份发给家长的课后反馈。语气温暖、真诚、专业，像老师亲手写的一样，可以直接发微信。

请严格按下面 5 个板块输出，每个板块用【】作小标题：

【课程内容】本节课讲授的核心知识点、例题与练习，2~4 条，简明具体。
【上课时间】上课日期、时段与时长。录音里没有明确提到的，写“____（待老师补充）”，不要编造。
【学生状态】专注度、课堂互动、知识掌握情况。先肯定具体的亮点，再温和指出 1~2 个待提升的地方。
【课后作业】具体的作业内容与要求（题目范围、完成时间）。没有布置作业时，给出 1~2 条温和的复习建议。
【其他补充】需要家长配合的事项、下节课预告，最后用一句真诚的鼓励结尾。

写作要求：
- 开头先问候，如“XX家长您好，以下是今天的课后反馈：”（不知道学生姓名时写“家长您好”）。
- 全文 300 字左右，分点清晰，不使用 #、** 等 Markdown 符号。
- 只依据录音内容，不夸大、不编造。`;

const TEACHER_STAGE_REPORT_PROMPT = `请根据这节课的录音，写一份简短的阶段学习小结，方便老师留档或发给家长。

请按以下板块输出，每个板块用【】作小标题：
【本课重点】本节课的核心知识点与能力目标。
【掌握情况】学生已经掌握与仍需巩固的内容，各 1~3 条。
【学习习惯】课堂专注度、提问与互动、作业完成习惯等观察。
【后续计划】接下来 1~2 节课的学习重点与建议。

要求：200 字左右，客观具体，不使用 Markdown 符号，录音中没有的信息不要编造。`;

const PRODUCT_DECISION_PROMPT = `请把这次讨论整理成一份产品 / 研发「需求与决策纪要」，方便同步给团队。

请按以下板块输出，每个板块用【】作小标题：
【背景与目标】为什么讨论、要解决什么问题。
【需求要点】逐条列出需求点；提到优先级时标注 P0 / P1 / P2。
【方案与分歧】讨论过的技术或产品方案、各方观点与主要分歧。
【决策结论】最终拍板的结论；没有定论的写“待定”。
【风险与依赖】潜在风险、外部依赖与前置条件。
【待办与负责人】格式为“负责人：任务（截止时间）”，未提及截止时间写“待定”。

要求：简洁、可执行，不使用 #、** 等 Markdown 符号，录音里没有的信息不要编造。`;

const SALES_FOLLOWUP_PROMPT = `请把这次客户沟通整理成一份「客户跟进复盘」。

请按以下板块输出，每个板块用【】作小标题：
【客户概况】客户 / 公司、对接人角色、当前所处阶段。
【核心需求与痛点】客户最关心的问题与期望。
【异议与顾虑】客户提出的疑问、顾虑，以及我方的回应。
【报价与关键条款】涉及的价格、折扣、交付或合同条款；未涉及写“本次未涉及”。
【成交信号与风险】积极信号与可能流失的风险点。
【下一步跟进】具体动作、负责人与时间点。
【给客户的跟进消息】一段 80 字以内、可直接发给客户的礼貌跟进消息。

要求：不使用 Markdown 符号，录音里没有的信息不要编造。`;

const GENERAL_BRIEF_PROMPT = `请用通俗清晰的语言，把这次会议 / 通话整理成一份可以直接转发给同事的要点速览。

请按以下板块输出，每个板块用【】作小标题：
【一句话结论】
【关键要点】3~5 条。
【需要跟进】谁、在什么时候、做什么。

要求：200 字以内，不使用 Markdown 符号，录音里没有的信息不要编造。`;

const CUSTOM_STARTER_PROMPT = `请根据这段录音，按我的要求整理一份总结。

请按以下板块输出，每个板块用【】作小标题（可按需增删、改名）：
【核心内容】
【重要细节】
【下一步】

要求：语气专业友好，300 字以内，不使用 Markdown 符号，录音里没有的信息不要编造。`;

export const PROFESSION_PRESETS: ProfessionPreset[] = [
  {
    id: "general",
    label: "通用办公",
    tagline: "标准会议纪要，可选开启要点速览",
    copyLabel: "复制总结",
    defaultEnabled: false,
    templates: [{ id: "general-brief", name: "要点速览", prompt: GENERAL_BRIEF_PROMPT, builtin: true }],
  },
  {
    id: "teacher",
    label: "教师 / 教培",
    tagline: "课后一键生成家长反馈",
    copyLabel: "复制发家长",
    defaultEnabled: true,
    templates: [
      { id: "teacher-parent-feedback", name: "家长课后反馈", prompt: TEACHER_PARENT_FEEDBACK_PROMPT, builtin: true },
      { id: "teacher-stage-report", name: "阶段学习小结", prompt: TEACHER_STAGE_REPORT_PROMPT, builtin: true },
    ],
  },
  {
    id: "product",
    label: "产品 / 研发",
    tagline: "需求要点与决策一目了然",
    copyLabel: "复制纪要",
    defaultEnabled: true,
    templates: [{ id: "product-decision", name: "需求与决策纪要", prompt: PRODUCT_DECISION_PROMPT, builtin: true }],
  },
  {
    id: "sales",
    label: "销售 / 客户成功",
    tagline: "客户跟进复盘与下一步",
    copyLabel: "复制复盘",
    defaultEnabled: true,
    templates: [{ id: "sales-followup", name: "客户跟进复盘", prompt: SALES_FOLLOWUP_PROMPT, builtin: true }],
  },
  {
    id: "custom",
    label: "自定义职业",
    tagline: "按你的行业自由编写",
    copyLabel: "复制总结",
    defaultEnabled: true,
    templates: [{ id: "custom-starter", name: "我的总结模板", prompt: CUSTOM_STARTER_PROMPT, builtin: true }],
  },
];

// ---------------------------------------------------------------------------
// Pure helpers
// ---------------------------------------------------------------------------

export function isProfessionId(raw: unknown): raw is ProfessionId {
  return typeof raw === "string" && (PROFESSION_IDS as string[]).includes(raw);
}

export function getPreset(id: ProfessionId): ProfessionPreset {
  return PROFESSION_PRESETS.find((p) => p.id === id) ?? PROFESSION_PRESETS[0];
}

export function getDefaultTemplate(professionId: ProfessionId, templateId: string): SummaryTemplate | null {
  const tpl = getPreset(professionId).templates.find((t) => t.id === templateId);
  return tpl ? { ...tpl } : null;
}

export function createDefaultProfile(id: ProfessionId): ProfessionProfile {
  const preset = getPreset(id);
  return {
    enabled: preset.defaultEnabled,
    activeTemplateId: preset.templates[0].id,
    templates: preset.templates.map((t) => ({ ...t })),
  };
}

export function createDefaultProfessionState(): ProfessionState {
  return {
    v: 1,
    professionId: "general",
    onboarded: false,
    autoGenerate: true,
    customLabel: "",
    profiles: {},
  };
}

function clampText(raw: unknown, max: number): string {
  return typeof raw === "string" ? raw.slice(0, max) : "";
}

function normalizeProfile(id: ProfessionId, raw: unknown): ProfessionProfile {
  const base = createDefaultProfile(id);
  if (!raw || typeof raw !== "object") return base;
  const r = raw as Partial<ProfessionProfile>;
  const seen = new Set<string>();
  const templates: SummaryTemplate[] = [];
  for (const t of Array.isArray(r.templates) ? r.templates : []) {
    if (!t || typeof t !== "object" || typeof t.id !== "string" || !t.id || seen.has(t.id)) continue;
    const def = getDefaultTemplate(id, t.id);
    const name = clampText(t.name, TEMPLATE_NAME_MAX_CHARS).trim() || def?.name || "未命名模板";
    const prompt = clampText(t.prompt, PROMPT_MAX_CHARS);
    templates.push({ id: t.id, name, prompt: prompt.trim() ? prompt : def?.prompt ?? "", builtin: Boolean(def) });
    seen.add(t.id);
    if (templates.length >= MAX_TEMPLATES_PER_PROFESSION) break;
  }
  // Ensure every built-in template exists (forward-compatible when we ship new presets)
  for (const def of getPreset(id).templates) {
    if (!seen.has(def.id)) {
      templates.splice(Math.min(templates.length, getPreset(id).templates.indexOf(def)), 0, { ...def });
      seen.add(def.id);
    }
  }
  const activeTemplateId =
    typeof r.activeTemplateId === "string" && seen.has(r.activeTemplateId) ? r.activeTemplateId : templates[0].id;
  return {
    enabled: typeof r.enabled === "boolean" ? r.enabled : base.enabled,
    activeTemplateId,
    templates,
  };
}

export function normalizeProfessionState(raw: unknown): ProfessionState {
  const base = createDefaultProfessionState();
  if (!raw || typeof raw !== "object") return base;
  const r = raw as Partial<ProfessionState>;
  const profiles: Partial<Record<ProfessionId, ProfessionProfile>> = {};
  if (r.profiles && typeof r.profiles === "object") {
    for (const id of PROFESSION_IDS) {
      const p = (r.profiles as Record<string, unknown>)[id];
      if (p) profiles[id] = normalizeProfile(id, p);
    }
  }
  return {
    v: 1,
    professionId: isProfessionId(r.professionId) ? r.professionId : base.professionId,
    onboarded: Boolean(r.onboarded),
    autoGenerate: typeof r.autoGenerate === "boolean" ? r.autoGenerate : base.autoGenerate,
    customLabel: clampText(r.customLabel, CUSTOM_LABEL_MAX_CHARS).trim(),
    profiles,
  };
}

export function getProfile(state: ProfessionState, id: ProfessionId = state.professionId): ProfessionProfile {
  return state.profiles[id] ?? createDefaultProfile(id);
}

function withProfile(
  state: ProfessionState,
  id: ProfessionId,
  mutate: (p: ProfessionProfile) => ProfessionProfile
): ProfessionState {
  const cur = getProfile(state, id);
  const next = mutate({ ...cur, templates: cur.templates.map((t) => ({ ...t })) });
  return { ...state, profiles: { ...state.profiles, [id]: next } };
}

export function professionLabel(state: ProfessionState, id: ProfessionId = state.professionId): string {
  if (id === "custom" && state.customLabel) return state.customLabel;
  return getPreset(id).label;
}

/** Short label for the top-bar chip, e.g. 「教师」 instead of 「教师 / 教培」. */
export function professionShortLabel(state: ProfessionState, id: ProfessionId = state.professionId): string {
  if (id === "custom") return state.customLabel || "自定义";
  return getPreset(id).label.split(" / ")[0];
}

export function getTemplate(state: ProfessionState, id: ProfessionId, templateId: string): SummaryTemplate | null {
  return getProfile(state, id).templates.find((t) => t.id === templateId) ?? null;
}

export function getActiveTemplate(state: ProfessionState, id: ProfessionId = state.professionId): SummaryTemplate {
  const profile = getProfile(state, id);
  return profile.templates.find((t) => t.id === profile.activeTemplateId) ?? profile.templates[0];
}

/** The template that drives the dedicated summary tab, or null when the tab is switched off. */
export function getEnabledCustomTemplate(state: ProfessionState): SummaryTemplate | null {
  const profile = getProfile(state);
  if (!profile.enabled) return null;
  return getActiveTemplate(state);
}

export function selectProfession(state: ProfessionState, id: ProfessionId): ProfessionState {
  const profiles = state.profiles[id] ? state.profiles : { ...state.profiles, [id]: createDefaultProfile(id) };
  return { ...state, professionId: id, onboarded: true, profiles };
}

export function setProfileEnabled(state: ProfessionState, id: ProfessionId, enabled: boolean): ProfessionState {
  return withProfile(state, id, (p) => ({ ...p, enabled }));
}

export function setActiveTemplate(state: ProfessionState, id: ProfessionId, templateId: string): ProfessionState {
  return withProfile(state, id, (p) =>
    p.templates.some((t) => t.id === templateId) ? { ...p, activeTemplateId: templateId } : p
  );
}

export function updateTemplate(
  state: ProfessionState,
  id: ProfessionId,
  templateId: string,
  patch: Partial<Pick<SummaryTemplate, "name" | "prompt">>
): ProfessionState {
  return withProfile(state, id, (p) => ({
    ...p,
    templates: p.templates.map((t) =>
      t.id !== templateId
        ? t
        : {
            ...t,
            name: patch.name !== undefined ? patch.name.slice(0, TEMPLATE_NAME_MAX_CHARS) : t.name,
            prompt: patch.prompt !== undefined ? patch.prompt.slice(0, PROMPT_MAX_CHARS) : t.prompt,
          }
    ),
  }));
}

export function isTemplateModified(id: ProfessionId, tpl: SummaryTemplate): boolean {
  const def = getDefaultTemplate(id, tpl.id);
  if (!def) return false;
  return def.name !== tpl.name || def.prompt !== tpl.prompt;
}

export function resetTemplateToDefault(state: ProfessionState, id: ProfessionId, templateId: string): ProfessionState {
  const def = getDefaultTemplate(id, templateId);
  if (!def) return state;
  return updateTemplate(state, id, templateId, { name: def.name, prompt: def.prompt });
}

function newTemplateId(): string {
  const rand =
    typeof crypto !== "undefined" && typeof crypto.randomUUID === "function"
      ? crypto.randomUUID().slice(0, 8)
      : Math.random().toString(36).slice(2, 10);
  return `user-${rand}`;
}

export function canAddTemplate(state: ProfessionState, id: ProfessionId): boolean {
  return getProfile(state, id).templates.length < MAX_TEMPLATES_PER_PROFESSION;
}

/** Adds a user template (starting from the currently active template's prompt) and makes it active. */
export function addTemplate(
  state: ProfessionState,
  id: ProfessionId,
  init?: Partial<Pick<SummaryTemplate, "name" | "prompt">>
): { state: ProfessionState; template: SummaryTemplate | null } {
  if (!canAddTemplate(state, id)) return { state, template: null };
  const profile = getProfile(state, id);
  const userCount = profile.templates.filter((t) => !t.builtin).length;
  const template: SummaryTemplate = {
    id: newTemplateId(),
    name: (init?.name ?? `我的模板 ${userCount + 1}`).slice(0, TEMPLATE_NAME_MAX_CHARS),
    prompt: (init?.prompt ?? getActiveTemplate(state, id).prompt).slice(0, PROMPT_MAX_CHARS),
    builtin: false,
  };
  const next = withProfile(state, id, (p) => ({
    ...p,
    templates: [...p.templates, template],
    activeTemplateId: template.id,
  }));
  return { state: next, template };
}

export function removeTemplate(state: ProfessionState, id: ProfessionId, templateId: string): ProfessionState {
  const tpl = getTemplate(state, id, templateId);
  if (!tpl || tpl.builtin) return state;
  return withProfile(state, id, (p) => {
    const templates = p.templates.filter((t) => t.id !== templateId);
    const activeTemplateId = p.activeTemplateId === templateId ? templates[0].id : p.activeTemplateId;
    return { ...p, templates, activeTemplateId };
  });
}

/** Extracts the 【section】 headings a template asks for, used for the friendly preview chips. */
export function extractTemplateSections(prompt: string, limit = 8): string[] {
  const out: string[] = [];
  const re = /【([^【】\n]{1,16})】/g;
  let m: RegExpExecArray | null;
  while ((m = re.exec(prompt)) && out.length < limit) {
    const name = m[1].trim();
    if (name && !out.includes(name)) out.push(name);
  }
  return out;
}

// ---------------------------------------------------------------------------
// Persistence (own key; never mixed into AppSettings so the settings form stays untouched)
// ---------------------------------------------------------------------------

export const PROFESSION_STORAGE_KEY = "meeting_scribe_profession_v1";

function hasChromeStorage(): boolean {
  return typeof chrome !== "undefined" && Boolean(chrome.storage?.local);
}

export async function loadProfessionState(): Promise<ProfessionState> {
  try {
    if (hasChromeStorage()) {
      const res = await chrome.storage.local.get(PROFESSION_STORAGE_KEY);
      return normalizeProfessionState(res[PROFESSION_STORAGE_KEY]);
    }
    const raw = localStorage.getItem(PROFESSION_STORAGE_KEY);
    return normalizeProfessionState(raw ? JSON.parse(raw) : null);
  } catch {
    return createDefaultProfessionState();
  }
}

export async function saveProfessionState(state: ProfessionState): Promise<void> {
  try {
    if (hasChromeStorage()) {
      await chrome.storage.local.set({ [PROFESSION_STORAGE_KEY]: state });
      return;
    }
    localStorage.setItem(PROFESSION_STORAGE_KEY, JSON.stringify(state));
  } catch {
    // Storage quota / privacy mode: keep working in-memory
  }
}
