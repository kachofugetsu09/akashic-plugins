# Prompt

本包提供人格、行为规则和输入时间材料，依赖 `context.materials.v4`。
消费者通过 Context 的授权配置选择材料 provider；Core 不预置这个选择。

插件首次 apply 只在缺失时创建 `memory/VEDA.md`；已有合法文件保持原始字节。初始化随实际安装插件启动，不需要第二次 setup 或独立 configure.py。空白、损坏或非 UTF-8 内容仍明确报错，不自动恢复默认人格。

显式恢复使用安装产物中的命令：

```sh
python /path/to/installed/prompt/persona.py --workspace /path/to/workspace
```

命令将默认模板写入 `memory/VEDA.md`。已有内容先保存原始字节备份，输出 JSON
包含目标、备份路径与两个 SHA-256；内容已经相同时不重写。运行前核对 workspace
和输出中的恢复点。模板随本包发布，可以由外部包替换，Core 无须修改。

正常 Prompt 读取不会创建、重置或修复缺失、空白或非 UTF-8 的人格文件。
更新插件不会覆盖已有 VEDA；恢复后的内容从下次材料组装生效。

## 工作时汇报进度

在「对话与智能体 → 助手名称与表达」中打开「工作时汇报进度」（布尔值，默认关闭），
模型会在多步任务开始时和有新发现时简短说明进展。实际频率因模型而异，结束后通常收进过程。
闲聊、单次查询或明确只要结果时，提示模型省略进度。

仅当来源为 `conversation`，且该来源最新输入是来自 Akashic 聊天（`akashic`）的用户消息时，
才在本次基础提示（`default_prompt`）末尾追加这段规则。开关不会改写 `memory/VEDA.md`，也不影响其他渠道或自动任务。

开关只保存在 `assistant_identity` 的 `work_commentary` 字段。使用 Self-CLI 时从
`self settings form list` 的 `configurations` 取该插件的完整 ID，用 `self settings show`
取得当前 `input_ref`，再用 `self settings save` 保存。提交 `null` 可清除覆盖。
回执为 `active` 后，下次材料组装使用新值，已发出的请求不变；身份服务换代短暂空档内，进度偏好保守按关闭处理。

升级时需同时更新 `assistant_identity` 与 `prompt`。前者的公共合同有变化，按宿主提示重启实例。
若身份服务未启用或仍为旧版，进度默认关闭。读取开关无需启用 `plugin_settings` 服务，
使用通用 Self-CLI 设置命令则需启用该服务和 UI。升级裁剪安装前请先补齐索引中列出的合同依赖。
如需回退到旧版 `assistant_identity`，请先在新版通过 `self settings save` 提交 `{"work_commentary": null}`
并等回执生效（确认 `values` 中已无该字段），避免旧版因禁止额外字段而校验失败。
