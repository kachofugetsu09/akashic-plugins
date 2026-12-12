import type { WebFactories, WebFactoryReader, WebFactoryRegistry, WebUiDisposer } from "@akashic/web-ui-v1";

type Name = keyof WebFactories;
type Provider = { owner: string; priority: number; value: WebFactories[Name] };

/** 每份候选目录独立解析。注册只在激活期开放，渲染期拿到稳定的组件和 Hook 身份。 */
export class WebFactoryTable {
  private readonly providers = new Map<Name, Provider[]>();
  private sealed = false;

  private readonly selected = new Map<Name, Provider>();

  /** 只在登记结束后选定实现。并列最高分不分先后，退回唯一的默认实现。 */
  seal(): string[] {
    this.sealed = true;
    const conflicts: string[] = [];
    for (const [name, entries] of this.providers) {
      const highest = Math.max(...entries.map((entry) => entry.priority));
      let winners = entries.filter((entry) => entry.priority === highest);
      if (winners.length > 1) {
        const owners = winners.map((entry) => entry.owner).sort().join("、");
        conflicts.push(`组件冲突 ${name}（${owners}）`);
        winners = entries.filter((entry) => entry.priority === 0);
      }
      if (winners.length === 1) this.selected.set(name, winners[0]);
    }
    return conflicts;
  }

  scope(owner: string, admitting: () => boolean, disposed: () => boolean, effects: WebUiDisposer[]): WebFactoryRegistry {
    const reader: WebFactoryReader = {
      has: (name) => {
        if (disposed() || !this.sealed) throw new Error("只能在组件目录生效期间查询");
        return this.selected.has(name);
      },
      get: <K extends Name>(name: K): WebFactories[K] => {
        if (disposed()) throw new Error(`${owner} 已卸载`);
        if (!this.sealed) throw new Error(`请在渲染时读取 ${name}`);
        const selected = this.selected.get(name);
        if (!selected) throw new Error(`${owner} 缺少界面组件 ${name}`);
        return selected.value as WebFactories[K];
      },
    };
    return {
      ...reader,
      provide: (name, value, priority = 0) => {
        if (!admitting() || disposed() || this.sealed) throw new Error("只能在模块激活期间注册界面组件");
        if (!/^[a-z][a-zA-Z0-9.-]*\.v[1-9]\d*$/u.test(name) || (typeof value !== "function" && (!value || typeof value !== "object"))
          || !Number.isSafeInteger(priority) || priority < 0) {
          throw new Error(`${owner} 注册了无效的界面组件 ${name}`);
        }
        const entries = this.providers.get(name) ?? [];
        const entry = { owner, value, priority };
        entries.push(entry);
        this.providers.set(name, entries);
        effects.push(() => {
          entries.splice(entries.indexOf(entry), 1);
          if (!entries.length) this.providers.delete(name);
        });
      },
    };
  }
}
