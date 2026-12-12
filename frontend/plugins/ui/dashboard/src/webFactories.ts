import type { WebFactories, WebFactoryReader, WebFactoryRegistry, WebUiDisposer } from "@akashic/web-ui-v1";

type Name = keyof WebFactories;
type Provider = { owner: string; priority: number; value: WebFactories[Name] };

/** 每份候选目录独立解析。注册只在激活期开放，渲染期拿到稳定的组件和 Hook 身份。 */
export class WebFactoryTable {
  private readonly providers = new Map<Name, Provider[]>();
  private sealed = false;

  seal(): void {
    this.sealed = true;
  }

  scope(owner: string, admitting: () => boolean, disposed: () => boolean, effects: WebUiDisposer[]): WebFactoryRegistry {
    const reader: WebFactoryReader = {
      get: <K extends Name>(name: K): WebFactories[K] => {
        if (disposed()) throw new Error(`${owner} 已卸载`);
        if (!this.sealed) throw new Error(`请在渲染时读取 ${name}`);
        const selected = this.providers.get(name)?.[0];
        if (!selected) throw new Error(`${owner} 缺少界面组件 ${name}`);
        return selected.value as WebFactories[K];
      },
    };
    return {
      ...reader,
      provide: (name, value, priority = 0) => {
        if (!admitting() || disposed() || this.sealed) throw new Error("只能在模块激活期间注册界面组件");
        if (!/^[a-z][a-zA-Z0-9.-]*\.v[1-9]\d*$/u.test(name) || typeof value !== "function" || !Number.isSafeInteger(priority)) {
          throw new Error(`${owner} 注册了无效的界面组件 ${name}`);
        }
        const entries = this.providers.get(name) ?? [];
        const conflict = entries.find((item) => item.priority === priority);
        if (conflict) throw new Error(`${name} 优先级 ${priority} 已由 ${conflict.owner} 注册`);
        const entry = { owner, value, priority };
        entries.push(entry);
        entries.sort((a, b) => b.priority - a.priority);
        this.providers.set(name, entries);
        effects.push(() => {
          entries.splice(entries.indexOf(entry), 1);
          if (!entries.length) this.providers.delete(name);
        });
      },
    };
  }
}

/** 只有页面构建时选入的资源包能在模块目录外提供基础件。 */
export function loadPageProviders() {
  const links = document.head.querySelectorAll<HTMLLinkElement>("link[rel=modulepreload][data-web-provider]");
  return [...links].map((link) => ({
    id: link.href,
    load: async (): Promise<{ activate(factories: WebFactoryRegistry): WebUiDisposer }> => {
      if (new URL(link.href).origin !== location.origin) throw new Error("界面组件包必须同源");
      return import(/* @vite-ignore */ link.href);
    },
  }));
}
