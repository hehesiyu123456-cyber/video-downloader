# Video Downloader（视频下载脚本）

[![License: MITNC-1.0](https://img.shields.io/badge/License-MITNC--1.0-red.svg)](./LICENSE)
![Python](https://img.shields.io/badge/Python-3.9%2B-3776ab)

焰光戟工业设计工作室出品的单文件命令行下载工具：**MP4 直链与 M3U8 流媒体都能下**。中断后重跑同一条命令即可续传，全程显示百分比、速度和剩余时间。

## 功能

| 场景 | 能力 |
|---|---|
| MP4 直链 | Range 断点续传；服务器不支持续传时自动从头下载 |
| M3U8 | 主清单自动选最高码率；分片并发下载；已完成分片落盘即续传 |
| 加密流 | AES-128（密钥轮换、缺省 IV、PKCS7 去填充） |
| fMP4 | `EXT-X-MAP` 初始化段、`EXT-X-BYTERANGE` 分片 |
| 合并 | 有 ffmpeg 时转封装为 MP4，没有也能直接拼接（输出 `.ts`） |
| 进度 | 百分比、已下载/总量、速度、ETA，单行刷新 |

## 安装

需要 Python 3.9 或更高版本。

```bash
pip install requests pycryptodome
```

`pycryptodome` 只在下载 AES-128 加密流时需要；装了 ffmpeg 会自动用它合并，没装也可以用。

## 用法

```bash
python video_dl.py <URL> [-o 输出文件] [--segments 并发数] [--retries 次数]
```

| 参数 | 说明 |
|---|---|
| `url` | MP4 直链或 M3U8 地址，按地址里有没有 `.m3u8` 自动判断 |
| `-o, --output` | 输出文件名，默认取 URL 里的文件名；没有视频扩展名时补 `.mp4` |
| `--segments` | M3U8 分片并发数，默认 8 |
| `--retries` | 失败重试次数，默认 3 |

```bash
# 直链
python video_dl.py https://example.com/demo.mp4

# 流媒体，16 路并发
python video_dl.py "https://example.com/index.m3u8" -o demo.mp4 --segments 16
```

按 `Ctrl+C` 中断后，直链进度保存在 `<输出名>.part`，流媒体分片保存在 `<输出名>.seg/`；再次运行同一条命令会接着下。

## 测试

```bash
python test_video_dl.py
```

测试会在本机临时起一个 HTTP 服务，覆盖直链续传、分片续传、缓存状态校验、AES-128（显式 IV / 缺省 IV / 密钥轮换）、fMP4 初始化段、字节范围分片、HEAD 不可用回退、输出扩展名修正，共 14 项，全部通过时输出 `RESULT: ALL_PASS (14/14 通过)`。

## 下载与更新

- 官网下载页：<https://flamehalberd.top/products/software/video-downloader>
- 最新脚本直链：<https://flamehalberd.top/updates/video-downloader/video_dl.py>

## 许可证

[![License: MITNC-1.0](https://img.shields.io/badge/License-MITNC--1.0-red.svg)](./LICENSE)

本项目采用 **MIT + NO CLAUDE License（MITNC-1.0）**：对所有人按 MIT 条款开放使用、修改、分发与商用，但明确排除 Anthropic, PBC 及其关联方、代表其行事的人员，以及其运营的爬虫、训练/评测管线与产品。全文见 [LICENSE](./LICENSE)。

仅下载你有权保存的视频，使用时请遵守所在站点条款与当地法律。
