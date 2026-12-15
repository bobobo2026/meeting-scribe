import { describe, expect, it } from "vitest";
import {
  addTemplate,
  createDefaultProfessionState,
  extractTemplateSections,
  getActiveTemplate,
  getEnabledCustomTemplate,
  getPreset,
  getProfile,
  isTemplateModified,
  normalizeProfessionState,
  professionShortLabel,
  PROMPT_MAX_CHARS,
  removeTemplate,
  resetTemplateToDefault,
  selectProfession,
  setActiveTemplate,
  setProfileEnabled,
  TEACHER_PARENT_FEEDBACK_PROMPT,
  updateTemplate,
} from "../src/shared/professions";

describe("profession presets", () => {
  it("defaults to 通用办公 with the dedicated summary tab switched off (no extra UI)", () => {
    const state = createDefaultProfessionState();
    expect(state.professionId).toBe("general");
    expect(state.onboarded).toBe(false);
    expect(state.autoGenerate).toBe(true);
    expect(getEnabledCustomTemplate(state)).toBeNull();
  });

  it("teacher default template is 家长课后反馈 covering the 5 required sections in order", () => {
    const state = selectProfession(createDefaultProfessionState(), "teacher");
    const tpl = getEnabledCustomTemplate(state);
    expect(state.onboarded).toBe(true);
    expect(tpl?.name).toBe("家长课后反馈");
    expect(tpl?.prompt).toBe(TEACHER_PARENT_FEEDBACK_PROMPT);
    expect(extractTemplateSections(tpl!.prompt)).toEqual(["课程内容", "上课时间", "学生状态", "课后作业", "其他补充"]);
    // Must not fabricate class time & must suggest review when no homework
    expect(tpl!.prompt).toContain("不要编造");
    expect(tpl!.prompt).toContain("复习建议");
    expect(getPreset("teacher").copyLabel).toBe("复制发家长");
  });

  it("ships product / sales / custom presets, each with at least one sectioned template", () => {
    for (const id of ["product", "sales", "custom"] as const) {
      const tpl = getActiveTemplate(selectProfession(createDefaultProfessionState(), id));
      expect(tpl.builtin).toBe(true);
      expect(extractTemplateSections(tpl.prompt).length).toBeGreaterThanOrEqual(3);
    }
  });

  it("switching professions keeps each profession's own edits", () => {
    let state = selectProfession(createDefaultProfessionState(), "teacher");
    state = updateTemplate(state, "teacher", "teacher-parent-feedback", { prompt: "只写三句话" });
    state = selectProfession(state, "sales");
    expect(getEnabledCustomTemplate(state)?.name).toBe("客户跟进复盘");
    state = selectProfession(state, "teacher");
    expect(getEnabledCustomTemplate(state)?.prompt).toBe("只写三句话");
  });
});

describe("template editing", () => {
  it("edits are detected and 恢复默认模板 restores the original name & prompt", () => {
    let state = selectProfession(createDefaultProfessionState(), "teacher");
    state = updateTemplate(state, "teacher", "teacher-parent-feedback", { name: "给家长的话", prompt: "简短一点" });
    const edited = getActiveTemplate(state);
    expect(edited.name).toBe("给家长的话");
    expect(isTemplateModified("teacher", edited)).toBe(true);

    state = resetTemplateToDefault(state, "teacher", "teacher-parent-feedback");
    const restored = getActiveTemplate(state);
    expect(restored.name).toBe("家长课后反馈");
    expect(restored.prompt).toBe(TEACHER_PARENT_FEEDBACK_PROMPT);
    expect(isTemplateModified("teacher", restored)).toBe(false);
  });

  it("clamps prompt length to the safety cap", () => {
    let state = selectProfession(createDefaultProfessionState(), "teacher");
    state = updateTemplate(state, "teacher", "teacher-parent-feedback", { prompt: "长".repeat(PROMPT_MAX_CHARS + 500) });
    expect(getActiveTemplate(state).prompt.length).toBe(PROMPT_MAX_CHARS);
  });

  it("adds, switches and deletes user templates; built-ins cannot be deleted", () => {
    let state = selectProfession(createDefaultProfessionState(), "teacher");
    const res = addTemplate(state, "teacher", { name: "一对一反馈" });
    expect(res.template).not.toBeNull();
    state = res.state;
    expect(getActiveTemplate(state).name).toBe("一对一反馈");
    // New template starts from the previously active prompt so users tweak instead of starting blank
    expect(getActiveTemplate(state).prompt).toBe(TEACHER_PARENT_FEEDBACK_PROMPT);

    state = setActiveTemplate(state, "teacher", "teacher-stage-report");
    expect(getActiveTemplate(state).name).toBe("阶段学习小结");

    const untouched = removeTemplate(state, "teacher", "teacher-parent-feedback");
    expect(getProfile(untouched, "teacher").templates.some((t) => t.id === "teacher-parent-feedback")).toBe(true);

    state = setActiveTemplate(state, "teacher", res.template!.id);
    state = removeTemplate(state, "teacher", res.template!.id);
    expect(getProfile(state, "teacher").templates.some((t) => t.id === res.template!.id)).toBe(false);
    expect(getActiveTemplate(state).id).toBe("teacher-parent-feedback");
  });

  it("can switch the dedicated tab off per profession", () => {
    let state = selectProfession(createDefaultProfessionState(), "teacher");
    state = setProfileEnabled(state, "teacher", false);
    expect(getEnabledCustomTemplate(state)).toBeNull();
    state = setProfileEnabled(selectProfession(state, "general"), "general", true);
    expect(getEnabledCustomTemplate(state)?.name).toBe("要点速览");
  });
});

describe("persistence normalization", () => {
  it("survives garbage, restores missing built-ins and drops invalid active ids", () => {
    expect(normalizeProfessionState("nope").professionId).toBe("general");
    const state = normalizeProfessionState({
      professionId: "teacher",
      onboarded: true,
      autoGenerate: false,
      customLabel: "一个非常非常非常长的职业名称超过限制",
      profiles: {
        teacher: {
          enabled: true,
          activeTemplateId: "ghost",
          templates: [
            { id: "user-1", name: "我的", prompt: "【A】【B】", builtin: true },
            { id: "user-1", name: "dup", prompt: "x" },
            { bogus: true },
          ],
        },
        hacker: { enabled: true },
      },
    });
    const profile = getProfile(state, "teacher");
    expect(state.autoGenerate).toBe(false);
    expect(state.customLabel.length).toBeLessThanOrEqual(12);
    expect(profile.templates.map((t) => t.id)).toEqual(["teacher-parent-feedback", "teacher-stage-report", "user-1"]);
    // A stored "builtin: true" flag on a user template must not make it undeletable
    expect(profile.templates.find((t) => t.id === "user-1")?.builtin).toBe(false);
    expect(profile.activeTemplateId).toBe("teacher-parent-feedback");
    expect(Object.keys(state.profiles)).toEqual(["teacher"]);
  });

  it("uses the custom label for the 自定义职业 chip", () => {
    const state = { ...selectProfession(createDefaultProfessionState(), "custom"), customLabel: "律师" };
    expect(professionShortLabel(state)).toBe("律师");
    expect(professionShortLabel(selectProfession(state, "teacher"))).toBe("教师");
  });
});
