# 模型网关与能力配置

Mobilerun 的 ZAI 配置和通用 OpenAI 兼容端点（OpenAI Compatible）共用同一传输层。本页说明可选模型、能力（上下文/图片/原生工具）如何解析，以及如何接入 Magpie 这类本地网关。

## 模型能力解析顺序

每次构造兼容客户端时按以下优先级解析能力，结果写入模型元数据并记录在日志（`Model capabilities for <model> ...`）：

1. **profile 显式配置**：`config.yaml` 中该 profile 的 `kwargs` 里的 `context_window`、`supports_images`、`native_tool_calling`。
2. **已核实静态目录**：仅收录有一手来源的条目（当前为 `glm-5.3-flash` 与 Magpie 目录中的 `zcode/GLM-5.3-Flash`：1M 上下文、支持图片、支持工具调用）。
3. **本地网关目录发现**：面向 loopback 地址（`127.0.0.1`、`localhost`、`::1`）的兼容端点，构造时以 2 秒超时读取一次 `GET <base>/models`，解析每项的上下文长度、图片输入与工具支持；成功结果进程内缓存，失败短周期负缓存。远程供应商不做在线发现，避免每次加载产生停顿，也不发送任何鉴权头到未知端点之外。
4. **保守默认**：未知模型上下文 **131072**，不支持图片与原生工具。

此前 llama-index 对未知兼容模型默认 `context_window=3900`，远低于现代端点真实容量，已改为上述默认值。

## ZAI

标准 API 与 Coding Plan 的候选列表均已加入官方核实的 `glm-5.3-flash`（Model Code 以官方文档为准；FlashX 是另一个模型，未加入）。

- 标准 API base：`https://api.z.ai/api/paas/v4`
- Coding Plan base：`https://api.z.ai/api/coding/paas/v4`
- 运行时供应商：`OpenAILike`（兼容传输）

选择 Flash 后自动获得 1M 上下文与图片/工具能力，无需手动配置。其他 ZAI 模型按保守默认处理；如需调整，在 profile 的 `kwargs` 中显式声明。注意标准 Key 与套餐 Key 按官方规则分别计费，切换端点不改变 Key 的计费类型。

## 接入 Magpie

Magpie 的本地网关（默认 `http://127.0.0.1:3425`）支持 OpenAI Chat/Responses、Anthropic Messages、Gemini 协议转换。在 `mobilerun configure` 中选择 **OpenAI Compatible**：

```yaml
# config.yaml 中对应 profile 的等效写法
provider: OpenAILike
provider_family: openai_like
model: zcode/GLM-5.3-Flash      # 或 group/<id>
api_base: http://127.0.0.1:3425/v1
api_key_source: env             # 网关本地调用令牌，按 Magpie 文档设置
kwargs:
  is_chat_model: true
```

- 模型 ID 保留 Magpie 返回的 `provider/model` 拼写；`zcode/GLM-5.3-Flash` 已在静态目录，能离线获得 1M/图片/工具能力。其他 Magpie 模型通过本地目录发现自动解析。
- **想只在 Magpie 里换模型**：先在 Magpie 创建一个路由组（例如 `magpie group add Mobilerun models=zcode/GLM-5.3-Flash routing=order`），然后 Mobilerun 的 `model` 固定写 `group/Mobilerun`（或组 ID），以后改组内成员即可，不动 Mobilerun 配置。
- 组 ID 不在静态目录中；Magpie 目录如果列出该组则会自动解析其能力，否则按保守默认（131072、无图片、无原生工具）。若组内要使用视觉模型，建议显式声明：

```yaml
kwargs:
  context_window: 1000000
  supports_images: true
  native_tool_calling: true
```

上游凭证、路由与故障切换由 Magpie 管理；Mobilerun 只保存网关地址与模型 ID。实际服务的上游以 Magpie 的 `X-Magpie-Provider` / `X-Magpie-Model` 响应头为准，Mobilerun 侧不重复记录账单信息。

## 原生工具调用

当能力解析判定 `native_tool_calling` 为真时，构造的客户端带 `supports_native_tool_calls=True` 且 `native_tool_api="chat_completions"`，FastAgent 将使用 Chat Completions 风格的函数定义与 `tool_choice=auto`。未判定时沿用 XML 工具协议，行为与既有兼容端点一致。显式 `native_tool_calling: false` 可强制 XML 路径。

## 已验证范围

- 静态目录条目：Z.AI 官方模型文档；`zcode/GLM-5.3-Flash` 来自本机 Magpie 目录的只读观测。
- 目录发现、能力解析与加载行为有单元测试覆盖；`zcode/GLM-5.3-Flash` 经真实网关目录验证过。
- 经网关的实际推理、截图理解与工具往返仍需在真实会话中验证后再用于重要工作流。
