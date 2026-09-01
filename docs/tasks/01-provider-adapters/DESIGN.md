# Provider adapter design

适配层只传递 `provider-adapter-v1` intent，并将供应商状态/错误映射为稳定枚举。Python 端不持有云供应商凭据；生产真实 API、重试、取消、费用与 artifact 仍由 Rust capability 负责。下面的 `ComfyUIAdapter` 是显式配置的自托管例外，用于本地协议适配和 fake HTTP 验证，不是生产 trusted capability 的替代。官方字段未在本仓库验证，因此未知状态和路由拒绝处理（fail-closed）。

补充的 `ComfyUIAdapter` 是自托管 HTTP 连接器，不属于云供应商适配器：它只接受显式的
`base_url`，调用 ComfyUI `/prompt`、`/history/{id}`、`/view` 和 `/interrupt`。`base_url` 必须是无
凭据、query 或 fragment 的绝对 HTTP(S) URL；`/history` ID 和 `/view` 输出字段会编码。下载只接受
由 `output_reference()` 生成的、含 `filename`、`subfolder` 和 `type` 三个字段的 `/view` 路径；文件名、
相对子目录与 `output`/`temp` 类型均会按 ComfyUI 输出命名空间校验（包括目录注解和 Windows 设备别名），
畸形 history 条目会被跳过，避免把适配器变成任意本地 HTTP 读取器。它拒绝重定向，且成功和错误
控制面响应均以 2 MiB 默认上限读取；下载上限默认为 512 MiB，畸形 JSON 或非对象成功响应一律
fail-closed。为避免预览图压过最终视频，`output_reference()` 跨所有节点按 legacy `gifs`/`videos`、
`images + animated` 或已知视频后缀、普通图片的顺序选择。这与固定版本 ComfyUI 的
[`SavedImages.as_dict()`](https://github.com/Comfy-Org/ComfyUI/blob/3216c62e9962c3babd28a4dfea6e5aef50b8fe16/comfy_api/latest/_ui.py#L44-L55)
将动画输出序列化为 `images` + `animated` 的形状相容；自定义节点并没有统一的媒体 schema。输出仍必须交给
capability 的 artifact store。测试使用标准库 fake HTTP server。

`DashScopeWanAdapter` 复用了 BugleCat `DashScopeMediaProvider` 的 Wan 契约（默认
`wan2.1-t2v-turbo`、`/api/v1`、异步 header、`output.task_id` 和 `output.task_status`）。
首轮轮询立即执行，非终态结果之间默认等待 15 秒，并保留 `max_polls` 上限；task ID 按单一路径
段 URL 编码。base URL 限制为无凭据、无 query/fragment 的绝对 HTTP(S) URL；adapter 拒绝
重定向并限制每个成功/错误响应默认 2 MiB，防止将 Bearer key 带到重定向目标或无界缓冲响应。
根 JSON、`output` 与 `results` 形状异常一律 fail-closed。真实 key、费用和生产取消语义仍由主项目
capability 管理；本项目只提供协议 adapter 和 fake HTTP 证据。该间隔遵循
[DashScope 视频 API 的轮询建议](https://help.aliyun.com/zh/model-studio/developer-reference/text-to-video-api-reference)；
重定向收紧参考了成熟 HTTP 客户端会在跨源重定向时剥离认证头的边界（例如
[Requests `rebuild_auth`](https://github.com/psf/requests/blob/5460f467b02e49471c0fd6cfc9ca0adab6351f98/src/requests/sessions.py)）；它不等同于真实 API、费用或 artifact 存储验证。
