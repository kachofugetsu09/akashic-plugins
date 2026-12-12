import type { ThemeFamilyRegistration, ThemeOverride, WebThemeRegistry } from "@akashic/web-ui-v1";
import {
  validateOverride,
  validateThemeFamilyRegistration,
  type ThemeFamily,
} from "../../../../../packages/akashic-theme/src/theme-runtime";

/** 每个模块独占自己的贡献与撤销句柄。候选目录提交前不写 DOM。 */
export class WebThemes {
  readonly registry: WebThemeRegistry = {
    register: (family) => this.register(family),
    override: (patch) => this.override(patch),
  };
  readonly families = new Set<ThemeFamily>();
  readonly patches = new Set<ThemeOverride>();
  private closed = false;

  constructor(public catalog: { themes(): WebThemes[]; syncThemes(): void }) {}

  private register(raw: ThemeFamilyRegistration) {
    const family = validateThemeFamilyRegistration(raw);
    const ids = new Set([family.light.id, family.dark.id]);
    for (const scope of this.catalog.themes()) {
      for (const item of scope.families) {
        if (item.id === family.id || ids.has(item.light.id) || ids.has(item.dark.id)) {
          throw new Error(`主题配色冲突，重复注册: ${family.id}`);
        }
      }
    }
    return this.add(this.families, family);
  }

  private override(raw: ThemeOverride) {
    const patch = validateOverride(raw);
    for (const scope of this.catalog.themes()) {
      for (const item of scope.patches) {
        if (item.themeId === patch.themeId && item.priority === patch.priority) {
          throw new Error(`主题 ${patch.themeId} 已有优先级 ${patch.priority} 的覆盖`);
        }
      }
    }
    return this.add(this.patches, patch);
  }

  close() {
    this.closed = true;
    this.families.clear();
    this.patches.clear();
  }

  private add<T>(items: Set<T>, item: T) {
    if (this.closed) throw new Error("主题模块已卸载");
    items.add(item);
    this.catalog.syncThemes();
    return () => {
      if (items.delete(item)) this.catalog.syncThemes();
    };
  }
}
