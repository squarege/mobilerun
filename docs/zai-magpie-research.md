# ZAI GLM-5.3-Flash 与 Magpie 接入调研

> **实施状态（2026-11-19）**：第五节的落地项已完成——`glm-5.3-flash` 加入 ZAI 两个模式候选；能力解析层（静态目录 + 本地网关目录发现 + 显式 kwargs 覆盖）见 `mobilerun/agent/providers/model_capabilities.py`；通用兼容客户端默认上下文从 3900 提升到 131072；恢复截图门控改为按能力判断；FastAgent 原生工具按能力启用。用法见 [模型网关与能力配置](model-gateways.md)。经 Magpie 的实际推理验证仍待真实会话确认。

调研日期：2026-11-19。范围为当前仓库源码、Z.AI/智谱官方文档、Magpie 官方文档与本机只读模型目录。本文记录可行性与实现建议，尚未修改模型配置、供应商实现或 Magpie 路由组。

## 结论

1. **可以添加 `glm-5.3-flash`，模型及准确 API ID 已由官方文档确认。** 当前只显示 `glm-4.7` 的是仓库内 ZAI Coding Plan 的静态候选表，不是服务端只支持该模型。向导已有自定义模型输入，运行时允许透传未知模型 ID。
2. **通用 Magpie 接入可行，已有 OpenAI Compatible 路径能构造指向 Magpie 的客户端。** 本机网关的只读 `/v1/models` 确实返回 `zcode/GLM-5.3-Flash`，并声明图片、工具、1M 上下文能力。目录结果不等于已验证该账号的实际推理可用性。
3. **若希望只在 Magpie 里更换模型，建议用固定路由组 `group/mobilerun`。** Mobilerun 保持该模型 ID，由 Magpie 管理组内上游。仅固定为具体的 `zcode/GLM-5.3-Flash` 时，更换另一个具体模型仍需改 Mobilerun 的 model 值。
4. **不能仅修改模型字符串和 Base URL 就认为全部能力已接好。** 当前恢复图片门控、通用客户端元数据、FastAgent 原生工具适配和模型审计需要一并处理。

## 一、GLM-5.3-Flash 的官方可用性

Z.AI 国际站和智谱国内站均发布了 GLM-5.3-Flash 的模型文档。准确 Model Code 为 `glm-5.3-flash`；FlashX 是另一个模型 `glm-5.3-flashx`，不应混用。官方切换指南明确：Coding Plan 的 Max、Pro、Lite 用户均可选择 GLM-5.3 和 GLM-5.3-Flash；FlashX 尚未加入套餐。[Z1][Z2][Z3]

| 项目 | 官方资料核实结果 |
| --- | --- |
| 标准 Chat Completions 模型名 | `glm-5.3-flash` |
| 图片能力 | 原生支持图片；也公布了视频、文本、文件输入及文本输出 |
| 上下文 | 1M，官方配置示例为 1000000 |
| 最大输出 | 128K；不能将最大输出与输入上下文混为一谈 |
| 工具能力 | Function Calling；官方 vision 请求 schema 的 `tool_choice` 只列出 `auto` |
| 思考参数 | `thinking.type` 只支持 enabled；effort 为 low、high、max |
| 官方推荐采样 | temperature=1、top_p=0.95；属于推荐值，不是本次性能测试结果 |

标准 Chat Completions 的国际地址是 `https://api.z.ai/api/paas/v4`，Coding Plan 的兼容地址是 `https://api.z.ai/api/coding/paas/v4`。国内对应地址使用 `https://open.bigmodel.cn`。标准模型 ID 不应直接附加 Claude Code 专用的 `[1m]` 后缀。[Z1][Z2][Z4]

**套餐与标准 API 是独立的接入条件。** 官方支持模型列表包含 Flash，但 Coding Plan 使用政策仍限定支持的工具；检索到的官方支持列表未列出 Mobilerun。自定义应用采用标准 API，或另行核实上游是否覆盖该用途。Magpie 的协议转发不会改变上游权益。2026-10-16 后新建标准 Key 与套餐 Key 的计费类型按 Key 区分；旧 Compatible Key 还有端点相关规则，不能仅凭 URL 认定走哪种额度。[Z3][Z4][Z5]

## 二、为什么当前菜单只有 glm-4.7

当前源码定位：

- `mobilerun/agent/providers/registry.py:313`：ZAI 标准模式的候选仍为 glm-5、glm-5v-turbo、glm-4.7；`ZAI_Coding` 的 `models` 只有 `("glm-4.7",)`。
- `mobilerun/cli/configure_wizard.py:146`：`_prompt_model_choice` 始终提供 **Enter custom model**，候选为空也可手动输入。
- `mobilerun/agent/providers/registry.py:399`：`normalize_model_id_for_variant` 对未识别模型返回原 ID，ZAI 没有封闭白名单校验。
- `mobilerun/agent/providers/setup_service.py:95`：旧版 glm-5 探测/回退逻辑只针对 `selection.model == "glm-5"`，不会因选择 Flash 自动改回 4.7。
- `mobilerun/agent/utils/llm_picker.py:870`：ZAI 复用 OpenAILike 传输，模型字符串可继续传入。

因此，“增加菜单候选”是小改动；“允许自定义模型名”已有基础。可同时为两个 ZAI 模式增加经官方核实的 Flash 候选，避免只更新标准 API 菜单而继续遗漏 Coding Plan 菜单。改变默认模型应与增加候选分开决定。

## 三、Magpie 的实际证据

本机运行的是 Magpie 0.1.4366，默认网关 `http://127.0.0.1:3425`。

只读验证：

- `GET /` 返回 JSON，声明 `/v1/chat/completions`、`/v1/responses`、`/v1/messages` 等协议入口。
- `GET /v1/models` 返回有效模型列表，包含以下目标条目；没有调用推理端点：

```json
{
  "id": "zcode/GLM-5.3-Flash",
  "context_window": 1000000,
  "max_output_tokens": 128000,
  "modalities": {"input": ["text", "image"], "output": ["text"]},
  "tool_call": true,
  "native_endpoints": ["/v1/messages"]
}
```

这是 **Magpie 返回的目标 ID**，与 ZAI 直连 ID `glm-5.3-flash` 分属不同命名层。接 Magpie 时应保留返回的供应商前缀和拼写。

Magpie 官方说明本地网关可在 OpenAI Chat、Responses、Anthropic Messages、Gemini 协议之间转换，保留流式、工具调用与 reasoning。因此该条目的原生入口是 Messages，并不排斥 Mobilerun 使用 Chat Completions 接入。[M1][M2]

现有通用配置路线为：

| 字段 | 候选配置 |
| --- | --- |
| 向导 Provider | OpenAI Compatible / `openai_like` |
| 运行时 Provider | `OpenAILike` |
| Chat Completions Base URL | `http://127.0.0.1:3425/v1` |
| 具体模型 ID | `zcode/GLM-5.3-Flash` |
| 本机文档默认调用 token | `magpie`；上游真实 Key 由 Magpie 管理 |

离线调用现有 `create_profile_for_variant` 和 `load_llm` 已成功构造上述客户端，没有保存配置。尚未验证 Mobilerun → Magpie → 指定 Flash 上游的实际推理、工具往返和截图理解。

Magpie 官方文档未列出 Mobilerun 的原生 Agents 配置适配。不能假定在 Magpie 的 Pi/Codex 设置里切模型会同步修改 Mobilerun；通用 URL 加具体模型或路由组可以独立工作。[M1][M2]

## 四、实现“只在 Magpie 换模型”

Magpie 的路由组可作为一个稳定模型 ID：`group/<id>`。官方文档明确支持更新成员、顺序、故障切换与会话亲和性。[M1][M2]

建议未来建立 `group/mobilerun`，让 Mobilerun 始终请求它。组内最初可以仅放 `zcode/GLM-5.3-Flash`，之后在 Magpie 调整成员，无需修改 Mobilerun 的具体模型字符串。这是建议的组名，**本次未创建**。

示意命令，未执行：

```bash
magpie group add Mobilerun models=zcode/GLM-5.3-Flash routing=order
```

随后 Mobilerun 的 model 固定为 `group/mobilerun`，Base URL 仍为本地 `/v1`。官方还提供 `model-map` 中间件做模型别名；对于当前需求，路由组已有管理界面与维护文档，优先采用组。[M1][M2][M3]

注意：切换模型不会自动补齐能力。组内若混合视觉与非视觉模型，需要约束能接图片的候选或进行能力判断；每次新运行应刷新能力，并记录运行中实际服务的上游，不能仅保留组名。

## 五、仓库里需要一并补齐的能力

### 1. 截图门控

`mobilerun/macro/recovery_agent.py:494` 的 `_supports_images()` 按 Provider 名判断，排除 OpenAILike 和 DeepSeek。ZAI 配置及 Magpie 通用配置的运行时都是 OpenAILike，因此当前路径不会附加恢复截图，即使模型目录明确声明支持图片。

需要把该判断改为模型能力判断，并允许明确的配置覆盖。全 AI 与恢复路径应使用同一能力来源，避免同一模型在两个模式下行为不一致。

### 2. 上下文元数据与历史策略

在本次离线构造的默认通用客户端中，`llm.metadata.context_window` 是 **3900**，不是目标目录中的 1000000。应从目录或显式配置传入正确元数据。

这不等于已证明每个请求被截到 3900 token。FastAgent 当前 `limit_history` 按消息条数裁剪，常量为 100，再按工具协议乘 2 或 3。扩大 context_window 本身也不会自动让它保留无限历史。后续应区分模型容量、发送的实际内容及历史裁剪规则。

### 3. 原生工具调用与协议

默认通用客户端的 `metadata.is_function_calling_model` 是 false，且没有 FastAgent 所需的 `supports_native_tool_calls` 标志。FastAgent 在 `fast_agent.py:182` 实际检查后者，不能只修改前一个元数据字段。

现有 `_load_deepseek` 的 Chat Completions 适配类是可复用的实现参照：声明原生工具能力及 `native_tool_api="chat_completions"`；`native_tools.py:21` 在该路径构造 Chat 风格函数定义，`tool_choice="auto"`。不能把 Responses 风格的扁平工具和 `required` 选项直接用于所有兼容服务。对 Flash 尤其应遵循官方只支持 auto 的选择规则。[Z1][Z6]

纯 JSON 决策的恢复循环与全 AI 的原生工具协议是不同场景，应分别验证，而不是只用一次文本 ping 判断全部可用。

### 4. 模型发现与手动兜底

Magpie 的 `/v1/models` 已被本机实际读取验证，并提供上下文、图片、工具及原生协议字段，适合用于动态菜单与能力映射。

ZAI 的公开 OpenAPI/index 中未确认可依赖的账号级 `/models` API；无鉴权 GET 被拒不能证明路由存在。通用发现必须允许端点不提供目录、暂时离线或元数据缺省，继续支持手动模型 ID 与显式能力配置，不能让配置向导强依赖远程目录。

### 5. 可观测性与网络验证

使用组或自动故障切换后，应分别记录：配置的组/别名、最终上游 provider/model、请求协议、是否附图、能力来源、请求耗时与错误。Magpie 文档说明实际服务者可通过 `X-Magpie-Provider`、`X-Magpie-Model` 观察；它的默认响应体可能继续使用请求的组名，不能只读取请求中的 model。[M3]

本地 HTTP 网关能把 Python 直连外网的路径改为 Python → 本地 Magpie → 上游，有机会绕开此前的 Python TLS 问题。模型目录可以来自缓存，本次目录成功不证明指定上游推理健康；后续应先验证最小文本、无副作用工具往返和合成图片，再进行只读设备测试。

## 六、建议实施顺序

1. 补齐 ZAI 的 Flash 候选，保留手动输入，增加准确的模型能力描述。
2. 建立通用兼容网关能力层：可选 `/v1/models` 发现、手动兜底、上下文/图片/工具/思考参数配置；Magpie 只是该机制的一个预设。
3. 提供 Magpie 本地地址预设、模型列表选择和稳定路由组选择。上游供应商凭证继续由 Magpie 管理。
4. 全 AI、恢复和隐藏辅助角色共用能力与连接配置；配置向导已有角色联动基础，应覆盖 app_opener、structured_output 等角色。
5. 验证文本、合成图片、工具调用、组成员切换及实际模型审计。稳定后才进入真实工作流验证。

这同时满足“现在新增一个模型”和“以后不反复改源码添加模型”的需求。无需先实现独立 Magpie 底层协议，主要工作在已有通用路径的能力、目录与审计支持。

## 验证范围

- 核实官方模型页、Coding Plan 模型切换页、密钥管理与使用政策，以及 Magpie 官方仓库/文档。
- 读取本机网关根信息及模型目录；未读取 Magpie 密钥文件或会话内容，未修改 Magpie。
- 在内存中构造现有通用客户端、检查其元数据；未保存 Mobilerun 配置，未进行指定上游的推理验证，未控制手机或启动巡检。
- 使用 Graphify 对 8 个相关源码文件做局部 AST 关系核对，190 节点、382 边；结构提取未调用 LLM。源码证据已回到原文件确认，不把知识图谱推断当作运行时验证。

## 主要来源

- [Z1：GLM-5.3-Flash/FlashX 官方模型页](https://docs.z.ai/guides/vlm/glm-5.3-flash.md)
- [Z2：官方 How to Switch Models](https://docs.z.ai/devpack/latest-model.md)
- [Z3：官方 Coding Plan Usage Policy](https://docs.z.ai/devpack/usage-policy.md)
- [Z4：官方 API Key Management Guide](https://docs.z.ai/devpack/notice/api-key-management.md)
- [Z5：官方 Tool Integration 支持范围](https://docs.z.ai/devpack/tool/others.md)
- [Z6：官方 Chat Completion API / schema](https://docs.z.ai/api-reference/llm/chat-completion.md)
- [Z7：国内站 GLM-5.3-Flash 官方模型页](https://docs.bigmodel.cn/cn/guide/models/vlm/glm-5.3-flash.md)
- [M1：Magpie 官方 README](https://github.com/yetone/magpie/blob/main/README.md)
- [M2：Magpie 官方 Reference：Routing groups](https://github.com/yetone/magpie/blob/main/docs/reference.md#routing-groups)
- [M3：Magpie 官方 Gateway routing and fallback](https://github.com/yetone/magpie/blob/main/docs/subsystems/gateway-routing.md)
- [M4：Magpie 官方文档索引](https://usemagpie.ai/llms.txt)

本机观测端点为 `http://127.0.0.1:3425/` 和 `http://127.0.0.1:3425/v1/models`，仅供当前机器验证；它们不是公开文档 URL。
