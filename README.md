# 作文骰（动态中外混采 · PWA 版）

一个独立的随机写作抽题机，像学校出作文题一样组合「题材 + 体裁 + 视角 + 写作限制」，每天由 GitHub Actions 自动抓取并改写 FT、Monocle、The New Yorker、The Economist 及中文精选源的 RSS。

## 目录结构

```
index.html                         # 主页面（支持添加到手机主屏幕 & 离线缓存）
manifest.json                      # PWA 应用清单
sw.js                              # 离线缓存 Service Worker
icon-192.png                       # 应用图标 192×192
icon-512.png                       # 应用图标 512×512
apple-touch-icon.png               # iOS 主屏幕图标 180×180
topics.json                        # 每日鲜题数据（由 Action 自动更新）
scripts/fetch_topics.py            # RSS 采集 + AI 改写脚本（零第三方依赖）
.github/workflows/update-topics.yml # 每日北京时间 07:00 定时任务
```

## 快速部署

1. 将解压后的所有文件按原目录结构上传到一个新的 GitHub 仓库（含隐藏目录 `.github/workflows/`）。
2. 进入 `Settings → Actions → General → Workflow permissions`，勾选 **Read and write permissions** 并保存。
3. 进入 `Settings → Secrets and variables → Actions → Secrets`，新建 **`GEMINI_API_KEY`**（默认调用 `gemini-3.5-flash-lite`）；不配也能先跑通原始 RSS。
   - 若改用 OpenAI / DeepSeek 等兼容接口：Secrets 加 `OPENAI_API_KEY`，Variables 加 `OPENAI_MODEL`、`OPENAI_BASE_URL`、`AI_PROVIDER=openai`。
4. 进入 `Settings → Pages`，Source 选 `Deploy from a branch` → `main` / `/(root)` 保存。
5. 进入 `Actions → Update Writing Topics → Run workflow` 手动跑一次，完成后用手机浏览器打开链接并「添加到主屏幕」。
