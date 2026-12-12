import type { ThemeOverride, WebThemeRegistry } from "@akashic/web-ui-v1";
import {
  validateOverride,
  validateThemeFamilyRegistration,
  type ThemeFamily,
} from "../../../../../packages/akashic-theme/src/theme-runtime";

/** 每个模块独占自己的贡献与撤销句柄。候选目录提交前不写 DOM。 */
export class WebThemes {
  readonly registry: WebThemeRegistry = {
    register: (family) => this.add(this.families, validateThemeFamilyRegistration(family)),
    override: (patch) => this.add(this.patches, validateOverride(patch)),
  };
  readonly families = new Set<ThemeFamily>();
  readonly patches = new Set<ThemeOverride>();
  private closed = false;

  constructor(readonly owner: string, private readonly admitting: () => boolean, public catalog: { syncThemes(): void }) {}

  close() {
    this.closed = true;
    this.families.clear();
    this.patches.clear();
  }

  private add<T>(items: Set<T>, item: T) {
    if (this.closed || !this.admitting()) throw new Error("只能在模块激活期间登记配色");
    items.add(item);
    this.catalog.syncThemes();
    return () => {
      if (items.delete(item)) this.catalog.syncThemes();
    };
  }
}

/** 按声明键排除全部冲突项，其余配色和页面仍可使用。 */
export function resolveThemes(scopes: WebThemes[]) {
  const owners = new Map<string, string[]>();
  const families = scopes.flatMap((scope) => [...scope.families].map((value) => ({
    owner: scope.owner, value, keys: [`family:${value.id}`, `theme:${value.light.id}`, `theme:${value.dark.id}`],
  })));
  const patches = scopes.flatMap((scope) => [...scope.patches].map((value) => ({
    owner: scope.owner, value, keys: [`override:${value.themeId}:${value.priority}`],
  })));
  for (const { owner, keys } of [...families, ...patches]) {
    for (const key of keys) owners.set(key, [...owners.get(key) ?? [], owner]);
  }
  const unique = ({ keys }: { keys: string[] }) => keys.every((key) => owners.get(key)!.length === 1);
  return {
    families: families.filter(unique).map(({ value }) => value),
    overrides: patches.filter(unique).map(({ value }) => value),
    conflicts: [...owners].filter(([, ids]) => ids.length > 1)
      .map(([key, ids]) => `配色冲突 ${key}（${ids.sort().join("、")}）`),
  };
}
