# AI Usage

macOS 桌面悬浮球，按所选开始时间统计 Antigravity、Codex、DeepSeek Harness 和 Pi 的本机 token 用量和美元估值。按住球体可以拖动，单击直接打开用量排行。悬浮球每 5 秒更新一次。

## 安装

从 [Releases](https://github.com/QianqiuerQS/antigravity-usage/releases/latest) 按芯片下载 macOS DMG（Apple Silicon 选 arm64，Intel 选 x86_64），双击 DMG，将 AI Usage.app 拖入应用程序。支持 macOS 13 及以上版本的 Apple Silicon 和 Intel Mac。应用内置 Python 运行时，使用发布包无需安装开发者工具。发布包使用临时签名，未经 Apple 公证。

## 查看用量

悬浮球按 Antigravity、Codex、DeepSeek、Pi 分别显示累计 USD，主面板也以来源卡片显示各自的累计 token 和 USD。主面板和悬浮球设置里的「首页显示来源」可以选择保留哪些来源，默认隐藏 Pi。单击悬浮球，可以按模型或会话标题查看 USD 和 token 排行。可通过日历或手动输入设置统计时段，查看输入、输出、思考、缓存和总 token，以及缓存读取命中率。拖动标题区域可独立移动面板。

应用运行时，打开 [本机用量面板](http://127.0.0.1:18742/) 即可按北京时间筛选并查看各模型明细。程序只读本机 Antigravity 会话库、Codex rollout、DeepSeek Harness 和 Pi 会话日志中的用量元数据。多账号共用同一套本地记录，切换账号时可以在悬浮球设置新的统计起点。金额为按模型价格换算的参考值，实际扣款请查阅账号账单。

## Codex 用量

程序也会读取 `~/.codex/sessions/` 与 `~/.codex/archived_sessions/` 下的 rollout 记录，把 Codex 线程合并到同一套统计和「按聊天线程」排行中。线程标题和模型信息来自 `~/.codex/state_5.sqlite`。用量按每次响应的 `last_token_usage` 计入，fork 线程继承自父线程的累计 token 基线不会重复统计。压缩的 `.jsonl.zst` 历史会话需要系统安装 `zstd`；解析结果会缓存到 `~/Library/Caches/antigravity-usage/codex-v2/`，之后只增量读取变化的日志。当前 Codex 统计不区分 ChatGPT 登录与 `custom`/`sub2api` 等自定义 provider，实际订阅额度仍以账号页为准。排行面板的来源筛选可单独查看 Codex、Antigravity、DeepSeek 或 Pi；按聊天线程显示时标题前会标注来源，例如 `Codex · 线程标题`。Codex 的 Guardian review 线程（包括 `codex-auto-review`）会自动忽略，不参与统计。Codex 模型按 OpenAI 官方标准价折算，长上下文和 DeepSeek 模型高峰/空闲价见面板内的价格说明。

## DeepSeek Harness 用量

程序也会读取 `~/.dsh/sessions/` 下的 `session.vN.jsonl.zstd`（兼容更早的 `session.jsonl.zstd`），按每条 `assistant/message` 的 token 用量计入同一套统计和线程排行。线程标题和模型信息来自 `~/.dsh/storages/session_projcache/sessions/`。Harness 使用 `zstd` 压缩会话日志；会话文件变化时会重新读取对应线程，未找到日志的线程则使用 Harness 的摘要缓存汇总，时间按最后活动时间归属。DeepSeek Flash 和 DeepSeek V4 Pro 使用官方峰谷价，其他模型按面板内的价格说明处理。

## Pi 用量

程序也会读取 `~/.pi/agent/sessions/` 下的 Pi coding-agent JSONL 会话，按每条 `assistant` 消息的 `usage` 统计输入、输出、思考、缓存 token。会话标题来自 `session_info` 事件，没有命名时使用首条用户消息的前缀。Pi 中使用的 Gemini 等模型沿用同一套价格表；来源前缀会显示为 `Pi · 线程标题`。

## 从源码运行

在项目目录运行 `python3 app.py` 打开网页面板。构建需要 Xcode Command Line Tools 和装有 PyInstaller 6.16.0 的 Python 3.12 环境。运行 `./build.sh`，生成的本机架构 DMG 位于 dist 目录。
