
## 组件和主题

在同步 `activate(ctx)` 中用 `ctx.factories.provide("model.capsule.v1", Picker, 10)` 提供实现。默认优先级为 0，数字较大者生效。同名同优先级会拒绝后注册的模块，并撤销它的其它登记。调用方在页面的 `render` 里用 `ctx.factories.get("model.capsule.v1")` 取组件，把本实例的数据和回调作为 props 传入。缺失时由挂载边界报告错误。接口见 [WebFactories](index.d.ts)。组件随目录生效，切换组件实现会重新挂载页面。

配色包可以只导出以下两项。宿主只传入 `themes`。同一宿主代次内，其它模块的代次、代码、样式和挂载合同都没有变化时，切换配色包保留已有页面与连接。

```ts
export const themeOnly = true;
export function activate({ themes }: Pick<WebHostContextV1, "themes">) {
  return themes.override({ themeId: "light", priority: 10, material: { primary: "#465e55" } });
}
```

用 `themes.register(family)` 提供完整的亮暗配色，用 `override` 局部修改指定主题的 material、domain 或 chart 颜色。覆盖按优先级由低到高合成，同一主题上的同优先级会冲突。目标暂缺时保留登记，卸载后恢复底色。纯配色包不能登记挂载点、附带样式表或启动其它服务。
