# OpenAI 兼容接口的模型发现

连接的 Base URL 若以 `/v1` 结尾，驱动读取 `GET /v1/models`。只有 `id` 的型号也可以发现。
每项能力单独记录来源。有效声明记为 `provider`，缺失或无效的字段由 `models.dev` 补全，仍无证据时记为 `unknown`。

| 能力 | 服务商字段 |
| --- | --- |
| 上下文窗口 | 依次取 `context_window`、`context_length`、`max_input_tokens` 中首个有效正整数，不叠加输出上限 |
| 最大输出 | `max_output_tokens`，与窗口一样也接受十进制整数字符串 |
| 输入模态 | `modalities.input` 或 `modalities` 数组，也接受 `input_modalities`。识别 `text`、`image`、`audio`，忽略输出模态 |
| 推理档位 | `reasoning_levels` 或 `supported_reasoning_levels` 数组，元素可为字符串或含 `effort`、`level` 之一的对象 |

已有连接执行 `model connection sync` 后，目录模型采用服务商新声明的值。若本次漏报，保留上次服务商声明，避免公共目录把网关实际支持的窗口放大。
手工添加的模型整行保留。目录模型中标记为 `user` 的字段也会保留，包括手动留空的上限。
