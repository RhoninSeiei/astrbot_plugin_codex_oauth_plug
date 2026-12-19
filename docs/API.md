# 开发接口

日常安装与授权见 [README](../README.md)。本文面向调用本插件的 AstrBot 插件开发者。

## 获取提供商

```python
provider = context.get_provider_by_id(provider_id)
if provider is None:
    raise RuntimeError("未找到指定模型提供商")
```

`provider_id` 使用 AstrBot 模型页面保存的实际 ID。类型为 `oauth_plug_openai_codex_chat_completion`，与内建 OAuth 类型独立。所有模型共享插件的账号授权；不要由调用方读取或更新令牌。插件重载或提供商被禁用后，调用方应通过 Context 重新获取实例，不应长期缓存已关闭的实例。

## 聊天与流式输出

```python
response = await provider.text_chat(
    prompt="分析这段内容",
    reasoning_effort="high",
)
print(response.completion_text)

async for response in provider.text_chat_stream(prompt="介绍这个项目"):
    # 流中包含增量片段和最终结果，按 AstrBot 当前版本的 is_chunk 语义处理。
    if getattr(response, "is_chunk", False):
        print(response.completion_text, end="")
```

保留 AstrBot 的图片输入、工具调用和上下文参数。流式请求发生中断后不会把已经输出的文本当作完整回复。

`response_format` 支持 `text`、`json_object` 和 `json_schema`，自动转换为 Responses 的 `text.format`。单次调用的格式优先于提供商配置，并保留 `text` 中其他设置。`json_schema` 需包含 `name` 和 `schema`；模型是否支持结构化输出由服务端决定。

完成状态允许空回复，拒绝内容作为文本返回。失败或未完成响应、畸形 SSE 会报错，错误信息不包含服务端原始正文。最终格式为 `json_object` 且输入缺少 JSON 提示时，插件会补充独立文本段，不修改助手历史。

无效工具参数不会进入 `tools_call_*` 可执行列表，同一响应的正常文本和有效调用继续保留。`rejected_tool_calls` 仅包含经过限制的 `name`、`call_id` 和固定错误码，不包含原始参数。支持该字段的宿主可由其 runner 处理；旧宿主只得到安全降级结果与固定提示，插件不进行隐藏重试，也不保证自动纠正。旧宿主在继续执行有效工具后可能替换这一提示，调用方可检查返回元数据。

推理强度从高到低依次取：

1. 单次 `reasoning.effort`。
2. 单次 `reasoning_effort`。
3. 提供商 `custom_extra_body.reasoning.effort`。
4. 提供商 `custom_extra_body.reasoning_effort`。

最终请求统一为 `reasoning.effort`。`off` 归一化为 `none`，旧模型不支持 `max` 时转换为 `xhigh`；`ultra` 不属于单次请求支持值。模型能力表中的默认强度仅为元数据，不会自动写入请求。

## 联网搜索

```python
response = await provider.text_chat(
    prompt="查找相关官方文档",
    oauth_web_search="live",
)
```

单次 `oauth_web_search` 可取 `disabled`、`cached`、`live` 或 `inherit`。省略或使用 `inherit` 时继承提供商设置。提供商设置未指定时使用插件高级设置，默认关闭。

提供商配置可包含：

```json
{
  "oauth_web_search": "live",
  "oauth_web_search_domains": ["example.com"]
}
```

搜索作为 Codex Responses 工具发送，支持与函数工具合并；冲突的工具定义会报错。返回结果保留服务端 URL 引用。是否搜索及搜索结果由服务端决定。

## 图片生成与参考图编辑

每张本地参考图和转换后的 GIF 首帧上限为 20 MiB。单次请求中，所有参考图转换为 URL 后合计最多 64 MiB。图片响应每个 SSE 事件或 WebSocket 消息最多 64 MiB，单次响应最多 128 MiB、16,384 个事件。超限或缺少完成事件时请求失败，调用方应先核实结果再决定是否重试。

```python
capabilities = getattr(provider, "capabilities", {})
if not capabilities.get("image_generate"):
    raise RuntimeError("当前提供商缺少生图能力")

reference_images = ["/tmp/reference.png"]
if reference_images and not capabilities.get("image_edit"):
    raise RuntimeError("当前提供商缺少参考图编辑能力")

images = await provider.generate_image(
    prompt="根据参考图重绘背景",
    model="gpt-5.6-sol",
    size="1024x1024",
    n=1,
    reference_images=reference_images,
    timeout=180.0,
    image_model="gpt-image-2.6-sunburst",  # 可选的实验性图片模型请求
)
for image in images:
    print(image.path, image.mime_type)
```

- `reference_images` 支持本地路径、`file://`、HTTP 图片 URL 和 `data:image/...`。
- `model` 是 Responses 主控聊天模型；`image_model` 是 `image_generation` 工具的实验性模型请求，支持 `gpt-image-2`、`gpt-image-2.5-flare`、`gpt-image-2.5-sunburst`、`gpt-image-2.6-flare`、`gpt-image-2.6-sunburst`。服务端可能忽略该字段，不能将其视为实际图片模型的选择保证。
- `image_model=None` 或省略时继承 `oauth_image_model` 配置，默认请求 `gpt-image-2.6-sunburst`；`image_model=""` 显式取消指定，即使配置中设有图片模型也不发送工具的 `model` 字段。仅可用关键字传入，兼容原有位置参数调用。
- 有参考图时默认 `action=edit`，无参考图时默认 `action=generate`，也可显式传入 `action`。
- `timeout` 为本次图片请求的超时秒数；省略或为 `None` 时使用提供商默认值，不修改其他调用的超时。
- `transport="http"` 为默认的历史接口；可在调用方确认 `image_websocket` 能力后传入 `transport="websocket"`。WebSocket 的 `timeout` 覆盖令牌刷新、连接、发送与接收的总时长。
- 结果对象保留 `path`、`mime_type`、`revised_prompt` 和 `raw`，新增 `frame_count` 和 `is_animated`。文件扩展名及 MIME 根据实际 PNG、JPEG、WebP、GIF 字节确定，GIF 原始字节和动画帧保持不变。
- 文件保存到插件配置的 `generated_image_dir`；留空时为 AstrBot data 下的 `generated/openai_oauth_images`。调用方负责发送、转存和后续文件管理。

### 图片格式与 GIF 边界

`generate_image()` 可通过关键字参数 `output_format="png"`、`"jpeg"` 或 `"webp"` 请求输出格式；省略时使用后端默认值。显式请求与返回格式不符时会报错，不会把返回内容伪装成所选格式。

2026-11-06 的 Codex OAuth 后端实测拒绝 `output_format="gif"`，因此该参数目前在请求前报错。公开 Image API 的 GIF 能力不等同于 Codex OAuth 能力，插件不承诺动画 GIF 生成或编辑。

本地文件和 data URL 的静态 GIF 会转成 PNG 参考图。动画 GIF 默认拒绝；需要仅编辑首帧时显式传入 `gif_input_mode="first_frame"`，原文件保持不变，生成结果不保留输入动画。`.gif` 远程 URL 需先由调用方保存为本地文件，再检查帧数；其他远程 URL 保持透传，由后端处理。

显式选择图片模型示例：`image_model="gpt-image-2.6-sunburst"`、`"gpt-image-2.5-sunburst"`、`"gpt-image-2"`。实测这三种请求均返回 PNG，但输出未包含实际图片模型字段，不能仅凭请求成功判断选择生效。

## 音频转录

```python
text = await provider.transcribe_audio(
    "/tmp/voice.wav",
    model="gpt-4o-transcribe",
    language="zh",
)
```

该接口需要账号额外具备 OpenAI 音频转录权限，聊天授权成功不代表具有转录权限。插件限制输入大小和执行时间，清理临时文件，并在提供商关闭时取消未完成请求。

如需在聊天的 `audio_urls` 中自动转录，设置 `oauth_audio_transcription=true`，可通过 `oauth_transcription_model` 指定转录模型。默认关闭，关闭时音频输入给出明确提示。

## 实时音频

`create_realtime_session(sdp_offer, model="gpt-live-1-codex", voice="cove", instructions="")` 接受调用方 WebRTC 的 SDP offer，返回插件管理的实时会话。调用方负责音频传输和界面，插件负责 OAuth 会话建立与控制通道。

```python
session = await provider.create_realtime_session(sdp_offer)
try:
    # 将 session.answer_sdp 交给调用方的 WebRTC 客户端。
    await session.send_text("请用中文回答")
    async for event in session.events():
        # 按事件类型处理文本、工具委托和状态；不要记录凭据。
        handle_event(event)
finally:
    await session.close()
```

Realtime 需要 `websockets>=15` 的 asyncio 客户端支持，且账号必须具有对应服务权限。该依赖仅在调用实时音频时加载；普通聊天与生图不依赖实时音频权限。非 WAV 音频转换还需要环境中的 FFmpeg。实际支持的模型和声音由服务端决定。

## 插件 Web API

以下均为 `POST`，使用 AstrBot Dashboard 的认证机制。Dashboard JWT 与开发者 OpenAPI Key 不可互换。

| 路径 | JSON 请求体 | 用途 |
| --- | --- | --- |
| `/api/plug/oauth-plug-openai-codex/start` | `{}` | 创建授权链接。 |
| `/api/plug/oauth-plug-openai-codex/complete` | `{"input":"完整回调地址或 JSON 凭据"}` | 完成授权。 |
| `/api/plug/oauth-plug-openai-codex/refresh` | `{}` | 手动刷新。 |
| `/api/plug/oauth-plug-openai-codex/test` | `{"model":"gpt-6-astra"}` | 测试模型，可省略 model。 |
| `/api/plug/oauth-plug-openai-codex/disconnect` | `{}` | 清除插件授权。 |

检查返回体的 `status` 和 `message`，不能仅凭 HTTP 200 判断业务成功。授权链接、回调、JSON 凭据和响应中的账号信息不得写入公开日志。

## 上下文预算边界

普通 AstrBot 无需安装定制核心。`get_model_context_metadata(model)` 异步返回账号目录中有效的 `context_window` 和 `max_context_window`；缺失时返回空字典。

`text_chat()`、`text_chat_stream()` 及由宿主主聊天或 `Context.tool_loop_agent()` 最终发出的提供商请求，都在发送前检查完整 Responses payload。检查使用实例创建时保存的预算配置，避免宿主自动推导写回将 `0` 改成手动模式。修改窗口设置后应由宿主重建提供商。

此检查只裁剪旧完整轮次，不调用额外模型生成摘要，不修改调用方历史。不可裁剪的内容超限时抛出插件的 `ContextBudgetExceeded`。官方 runner 在提供商调用前的压缩策略仍由 AstrBot 管理；插件不能恢复已被宿主删除的历史，也不承诺不同模型 fallback 的上游历史隔离。

`LLMResponse.usage` 保留最终响应实际报告的用量。请求内失败重试的用量只用于统计合计，不混入最终响应。部分字段和缺失用量在旧宿主的显示方式由其 `TokenUsage` 与统计接口决定。实时音频仅在宿主提供明确快照更新接口时写入统计，不建立额外数据库。

## 2026-11-20 兼容基线

插件直接使用 OAuth HTTP 协议，没有内嵌或启动 Codex CLI。客户端请求标记同步 [Codex 0.171.0](https://github.com/openai/codex/releases/tag/rust-v0.171.0)，型号及推理能力参考该标签的 `codex-rs/models-manager/models.json`。GPT-6.2 Sol 默认窗口 500K、Astra 272K，仍以账号目录为优先；GPT-6.1 Sol 和 Terra 的 `low` 至 `max` 来自同一目录。该目录未列出 Terra 的 `none`，但维护会话用 0.171.0 客户端标记直接请求官方 Codex Responses 获得 HTTP 200 和 `response.completed`，因此 Terra 保留 `none`，`off` 仍归一化为 `none`。`ultra` 的自动任务委派不由此 Provider 实现。未设置强度时继续由后端决定，不强行发送目录默认值。

CI 采用官方 AstrBot 4.29.4 和 [OpenAI Python SDK 3.57.0](https://github.com/openai/openai-python/releases/tag/v3.57.0)，显式打印并校验 SDK 版本。SDK 由 AstrBot 管理，插件不会自行升级运行宿主的依赖。CI 使用模拟上游响应验证插件行为。上面的 Terra 验证仅覆盖官方后端接受 `none`，不代表插件端到端的账号可用性、满窗口或吞吐验证。
