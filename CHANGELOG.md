# Changelog

本项目遵循 [Keep a Changelog](https://keepachangelog.com/zh-CN/1.1.0/) 风格维护变更记录。

## [v0.4.4] - 2026-08-17

> 借鉴 GitHub 上高星 AstrBot 插件（self-learning、livingmemory、proactive-chat 等）的工程最佳实践，提升插件市场可发现性与配置健壮性。

### Added
- `metadata.yaml` 补齐插件市场字段：`short_desc`、`tags`、`features`、`keywords`、`license`、`astrbot_version`、`support_platforms`，便于插件市场分类与检索。
- 新增根目录 `CHANGELOG.md`，建立版本变更记录规范。
- 新增根目录 `__init__.py`，规范包结构。

### Changed
- `_conf_schema.json` 全面补充 `hint` 说明，并给 `webui_password` 增加 `_secret` 标记（密码以密文保存，不回显明文）。

### Fixed
- **修复 `_conf_schema.json` 中 `webui_password` 的非法配置类型 `str` → `string`**：AstrBot 支持的配置类型里没有 `str`，单行文本应为 `string`。此前会导致插件配置解析报「不受支持的配置类型 str」、插件无法正常加载。
- **修复 Dashboard 自检面板 `self_check` 返回结构重复 `status` 键**：Dashboard bridge 会对 `{"status":"ok","data":value}` 自动解包成 `value`，若 `data` 内部还带 `status`，前端用 `data.status` 判断会误判并取到 `undefined`，导致自检面板一直显示空壳。已移除内层 `status`。

## [v0.4.3] - 2026-08-17

### Fixed
- `_conf_schema.json` 中 `webui_password` 非法类型 `str` → `string`（注：v0.4.4 已合并更全面的修复，此处仅记录历史）。

## [v0.4.2] - 2026-08-16

### Added
- `/backup files`：逐个列出备份文件清单（位置 / 条数 / 大小 / 最近内容预览）。
- `/backup stats` 补充「备份位置 / 最近备份时间 / 已备份内容」展示。
- Dashboard 概览页「数据与连接自检」面板。
- 协作页不再静默吞错，鉴权失败会提示「需登录 Dashboard」。

### Changed
- README 补充 FAQ「备份在哪里 / 什么时候 / 备份了什么」。

## [v0.4.1] - 2026-08-16

### Changed
- Dashboard 页面增强自检与认证排查提示，收录 AstrBot 开发文档。

## [v0.3.0] - 2026-08-16

### Changed
- 使用混合检索（BM25 + FAISS，RRF 融合）重写检索层。
