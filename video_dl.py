#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""视频下载脚本：支持 MP4 直链与 M3U8 流媒体，断点续传，实时进度。

用法:
    python video_dl.py <URL> [-o 输出文件] [--segments 并发数] [--retries 次数]

MP4 直链: 通过 Range 请求从 .part 文件断点续传。
M3U8:     已完成的分片落盘即续传，全部完成后合并（优先 ffmpeg，缺省时拼接）。
支持:     AES-128（含密钥轮换与缺省 IV）、EXT-X-MAP 初始化段、EXT-X-BYTERANGE。
加密流需要 pycryptodome。
"""

import argparse
import concurrent.futures
import json
import os
import re
import shutil
import subprocess
import sys
import threading
import time
from urllib.parse import urljoin

import requests

CHUNK = 256 * 1024
UA = "Mozilla/5.0 (Windows NT 10.0; Win64; x64) fh-video-dl/1.1"


def fmt_size(n):
    for unit in ("B", "KB", "MB", "GB"):
        if n < 1024 or unit == "GB":
            return "%.1f%s" % (n, unit)
        n /= 1024.0


def fmt_eta(sec):
    if sec <= 0 or sec != sec:  # NaN 防护
        return "--:--"
    sec = int(sec)
    return "%02d:%02d:%02d" % (sec // 3600, sec % 3600 // 60, sec % 60)


class Progress:
    """单行实时进度：百分比、已下载/总量、速度、ETA。

    unit="bytes" 用于直链下载；unit="count" 用于 M3U8 分片（进度单位是"片"）。
    """

    def __init__(self, total, unit="bytes"):
        self.total = total
        self.unit = unit
        self.done = 0
        self.t0 = time.time()
        self.speed = 0.0
        self._last = time.time()
        self._acc = 0
        self._label = ""

    def _fmt(self, n):
        return fmt_size(n) if self.unit == "bytes" else "%d片" % n

    def _fmt_speed(self):
        if self.unit == "bytes":
            return fmt_size(self.speed) + "/s"
        return "%.1f片/s" % self.speed

    def add(self, n):
        self.done += n
        self._acc += n
        now = time.time()
        dt = now - self._last
        if dt >= 0.5:
            self.speed = 0.7 * self.speed + 0.3 * (self._acc / dt)
            self._acc = 0
            self._last = now
        self.show()

    def show(self, label=None):
        if label is not None:
            self._label = label
        if self.total > 0:
            pct = min(100.0, self.done * 100.0 / self.total)
            bar = "#" * int(pct / 2.5)
            line = ("[%-40s] %5.1f%%  %s/%s  %s  ETA %s  %s" % (
                bar, pct, self._fmt(self.done), self._fmt(self.total),
                self._fmt_speed(),
                fmt_eta((self.total - self.done) / self.speed if self.speed else 0),
                self._label))
        else:
            line = ("%s  %s  %s  %s" % (self._fmt(self.done), self._label,
                                        self._fmt_speed(), fmt_eta(0)))
        sys.stdout.write("\r" + line.ljust(84))
        sys.stdout.flush()

    def finish(self):
        sys.stdout.write("\r" + " " * 84 + "\r")
        sys.stdout.flush()
        print("完成: %s%s 用时 %s" % (
            self._label + " " if self._label else "",
            self._fmt(self.done), fmt_eta(time.time() - self.t0)))


def http_get(url, headers=None, stream=False, retries=3):
    last = None
    for i in range(retries):
        try:
            r = requests.get(url, headers={"User-Agent": UA, **(headers or {})},
                             stream=stream, timeout=30)
            r.raise_for_status()
            return r
        except Exception as e:  # noqa: BLE001
            last = e
            time.sleep(1.5 * (i + 1))
    raise RuntimeError("请求失败 %s: %s" % (url, last))


def probe_size(url):
    """探测文件大小。HEAD 不可用（异常/无长度）时返回 0，由后续 GET 决定。"""
    try:
        head = requests.head(url, headers={"User-Agent": UA}, timeout=30,
                             allow_redirects=True)
        return int(head.headers.get("Content-Length") or 0)
    except Exception:  # noqa: BLE001
        return 0


# ---------------------------------------------------------------- MP4 直链

def download_direct(url, out, retries):
    """MP4/普通文件直链下载，Range 断点续传。"""
    tmp = out + ".part"
    total = probe_size(url)
    have = os.path.getsize(tmp) if os.path.exists(tmp) else 0
    if total and have >= total:  # 已下完但未改名
        os.replace(tmp, out)
        print("已有完整缓存，直接完成。")
        return out
    range_headers = {}
    if have and total:
        range_headers["Range"] = "bytes=%d-" % have
    r = http_get(url, headers=range_headers, stream=True, retries=retries)
    if have and r.status_code != 206:
        print("服务器不支持续传（HTTP %d），从头下载。" % r.status_code)
        have = 0
        mode = "wb"
    else:
        mode = "ab"
    if not total:
        total = int(r.headers.get("Content-Length") or 0)
    prog = Progress(total)
    prog.done = have
    prog.show("续传" if have else "下载")
    try:
        with open(tmp, mode) as f:
            for chunk in r.iter_content(CHUNK):
                if chunk:
                    f.write(chunk)
                    prog.add(len(chunk))
    except KeyboardInterrupt:
        print("\n已暂停，进度保留在 %s，再次运行同一命令即可续传。" % tmp)
        raise SystemExit(130)
    if total and prog.done < total:
        raise RuntimeError("连接中断，进度已保留，重新运行可续传。")
    os.replace(tmp, out)
    prog.finish()
    return out


# ---------------------------------------------------------------- M3U8

def parse_m3u8(text, base_url):
    """解析播放列表。

    返回 (variants, segments, init_segment)：
      variants     [(bandwidth, url)]，主清单时非空
      segments     [dict(url, dur, key, seq, byte_range)]，key 为该分片生效的密钥
      init_segment dict(url, byte_range) 或 None（EXT-X-MAP，fMP4 初始化段）
    """
    variants, segs = [], []
    init = None
    key = None
    seq = 0
    pending_range = None
    range_offsets = {}  # 同一 URL 上一次 BYTERANGE 的结束位置
    lines = [ln.strip() for ln in text.splitlines()]

    for i, line in enumerate(lines):
        if line.startswith("#EXT-X-MEDIA-SEQUENCE"):
            m = re.search(r":(\d+)", line)
            if m:
                seq = int(m.group(1))
        elif line.startswith("#EXT-X-STREAM-INF"):
            bw = re.search(r"BANDWIDTH=(\d+)", line)
            uri = lines[i + 1] if i + 1 < len(lines) else ""
            variants.append((int(bw.group(1)) if bw else 0, urljoin(base_url, uri)))
        elif line.startswith("#EXT-X-KEY"):
            method = re.search(r"METHOD=([A-Za-z0-9-]+)", line)
            method = method.group(1).upper() if method else "NONE"
            if method == "NONE":
                key = None
            else:
                iv = re.search(r"IV=0[xX]([0-9a-fA-F]+)", line)
                uri = re.search(r'URI="([^"]+)"', line)
                key = {
                    "method": method,
                    "uri": urljoin(base_url, uri.group(1)) if uri else None,
                    "iv": bytes.fromhex(iv.group(1).zfill(32)) if iv else None,
                }
        elif line.startswith("#EXT-X-MAP"):
            uri = re.search(r'URI="([^"]+)"', line)
            br = re.search(r'BYTERANGE="(\d+)(?:@(\d+))?"', line)
            if uri:
                url = urljoin(base_url, uri.group(1))
                init = {"url": url, "byte_range": _make_range(br, url, range_offsets)}
        elif line.startswith("#EXT-X-BYTERANGE"):
            pending_range = line.split(":", 1)[1] if ":" in line else None
        elif line and not line.startswith("#"):
            url = urljoin(base_url, line)
            dur = 0.0
            if i > 0 and lines[i - 1].startswith("#EXTINF"):
                m = re.match(r"#EXTINF:([\d.]+)", lines[i - 1])
                if m:
                    dur = float(m.group(1))
            byte_range = None
            if pending_range:
                m = re.match(r"(\d+)(?:@(\d+))?", pending_range)
                if m:
                    byte_range = _make_range(m, url, range_offsets)
            segs.append({"url": url, "dur": dur, "key": key, "seq": seq,
                         "byte_range": byte_range})
            seq += 1
            pending_range = None
    return variants, segs, init


def _make_range(m, url, range_offsets):
    """把 BYTERANGE 规格转成 (start, end)。缺省偏移时接续同 URL 的上一段。"""
    if not m:
        return None
    length = int(m.group(1))
    offset = int(m.group(2)) if m.group(2) else range_offsets.get(url, 0)
    start, end = offset, offset + length - 1
    range_offsets[url] = end + 1
    return (start, end)


def unpad_pkcs7(data):
    """剥离 PKCS7 填充；非标准填充时原样返回。"""
    if not data:
        return data
    n = data[-1]
    if 1 <= n <= 16 and data[-n:] == bytes([n]) * n:
        return data[:-n]
    return data


def decrypt_aes128(data, key_data, iv):
    """AES-128-CBC 解密并去填充。iv 缺省时按媒体序号生成 128 位大端 IV。"""
    from Crypto.Cipher import AES
    cipher = AES.new(key_data, AES.MODE_CBC, iv)
    aligned = len(data) - len(data) % 16
    if aligned <= 0:
        return b""
    return unpad_pkcs7(cipher.decrypt(data[:aligned]))


class KeyStore:
    """按 URI 缓存密钥，避免分片并发时重复拉取。"""

    def __init__(self, retries):
        self._cache = {}
        self._lock = threading.Lock()
        self._retries = retries

    def get(self, uri):
        with self._lock:
            if uri in self._cache:
                return self._cache[uri]
        raw = http_get(uri, retries=self._retries).content
        if len(raw) != 16:
            raise RuntimeError("密钥长度异常: %d" % len(raw))
        with self._lock:
            self._cache[uri] = raw
        return raw


def seg_path(seg_dir, idx, ext):
    return os.path.join(seg_dir, "%05d.%s" % (idx, ext))


def prepare_seg_dir(seg_dir, state_path, state):
    """校验分片缓存是否属于当前任务，不一致则清空，避免混入旧分片。"""
    if os.path.isdir(seg_dir):
        old = None
        if os.path.exists(state_path):
            try:
                with open(state_path, encoding="utf-8") as f:
                    old = json.load(f)
            except Exception:  # noqa: BLE001
                old = None
        if old is None:
            if any(re.match(r"^\d{5}\.", n) or n.startswith("init.")
                   for n in os.listdir(seg_dir)):
                print("发现无状态记录的分片缓存，清理后重新下载。")
                shutil.rmtree(seg_dir, ignore_errors=True)
        elif (old.get("url") != state["url"] or old.get("count") != state["count"]
              or old.get("ext") != state["ext"]):
            print("缓存与当前任务不一致，清理后重新下载。")
            shutil.rmtree(seg_dir, ignore_errors=True)
    os.makedirs(seg_dir, exist_ok=True)
    with open(state_path, "w", encoding="utf-8") as f:
        json.dump(state, f)


def fetch_item(item, path, keystore):
    """下载单个分片/初始化段，按需解密。返回写入的字节数。"""
    headers = {}
    if item.get("byte_range"):
        start, end = item["byte_range"]
        headers["Range"] = "bytes=%d-%d" % (start, end)
    r = http_get(item["url"], headers=headers, retries=1)
    if item.get("byte_range") and r.status_code != 206:
        raise RuntimeError("服务器忽略 Range 请求（HTTP %d）" % r.status_code)
    data = r.content
    key = item.get("key")
    if key and key["method"] == "AES-128":
        key_data = keystore.get(key["uri"])
        iv = key["iv"] or item["seq"].to_bytes(16, "big")
        data = decrypt_aes128(data, key_data, iv)
    tmp = path + ".dl"
    with open(tmp, "wb") as f:
        f.write(data)
    os.replace(tmp, path)
    return len(data)


def download_segments(segs, init, seg_dir, ext, workers, retries):
    """并发下载分片；已存在且非空的分片直接跳过（断点续传）。"""
    keystore = KeyStore(retries)
    todo, done_cnt = [], 0
    for idx, item in enumerate(segs):
        path = seg_path(seg_dir, idx, ext)
        if os.path.exists(path) and os.path.getsize(path) > 0:
            done_cnt += 1
        else:
            todo.append((item, path))

    init_path = os.path.join(seg_dir, "init." + ext)
    init_todo = None
    if init and not (os.path.exists(init_path) and os.path.getsize(init_path) > 0):
        init_todo = (init, init_path)

    prog = Progress(len(segs), unit="count")
    prog.done = done_cnt
    lock = threading.Lock()
    prog.show("分片 %d/%d" % (done_cnt, len(segs)))

    def work(job):
        item, path = job
        last = None
        for attempt in range(retries):
            try:
                fetch_item(item, path, keystore)
                with lock:
                    prog.add(1)
                    prog.show("分片 %d/%d" % (prog.done, len(segs)))
                return True
            except Exception as e:  # noqa: BLE001
                last = e
                time.sleep(1.0 * (attempt + 1))
        print("\n分片失败 %s: %s" % (os.path.basename(path), last))
        return False

    jobs = ([init_todo] if init_todo else []) + todo
    ok = True
    with concurrent.futures.ThreadPoolExecutor(workers) as pool:
        for res in pool.map(work, jobs):
            ok = ok and res
    if not ok:
        raise RuntimeError("存在失败分片，重新运行同一命令可续传。")
    prog.finish()


def merge_segments(seg_dir, count, ext, out):
    """合并分片。优先 ffmpeg（转封装），失败则原始拼接。

    返回 (是否 ffmpeg 成功, 实际输出路径)。原始拼接得到的是 TS 流，
    输出名以 .mp4 结尾时改用 .ts，避免扩展名与内容不符。
    """
    listing = os.path.join(seg_dir, "list.txt")
    parts = []
    init_path = os.path.join(seg_dir, "init." + ext)
    if os.path.exists(init_path):
        parts.append(init_path)
    parts += [seg_path(seg_dir, i, ext) for i in range(count)]

    with open(listing, "w", encoding="utf-8") as f:
        for p in parts:
            f.write("file '%s'\n" % os.path.abspath(p).replace("\\", "/").replace("'", r"\'"))

    if shutil.which("ffmpeg"):
        print("ffmpeg 合并为 %s ..." % out)
        rc = subprocess.call(["ffmpeg", "-y", "-loglevel", "error",
                              "-f", "concat", "-safe", "0", "-i", listing,
                              "-c", "copy", out])
        if rc == 0:
            return True, out
        print("ffmpeg 失败(rc=%d)，改为原始拼接。" % rc)

    target = out
    if out.lower().endswith(".mp4"):
        target = out[:-4] + ".ts"
        print("原始拼接得到 TS 流，输出改为 %s" % target)
    with open(target, "wb") as dst:
        for p in parts:
            with open(p, "rb") as src:
                shutil.copyfileobj(src, dst, CHUNK)
    return False, target


def download_m3u8(url, out, workers, retries):
    r = http_get(url)
    variants, segs, init = parse_m3u8(r.text, url)
    if variants and not segs:
        best = max(variants, key=lambda v: v[0])[1]
        print("主清单，选择最高码率: %s" % best)
        r = http_get(best)
        variants, segs, init = parse_m3u8(r.text, best)
    if not segs:
        raise RuntimeError("未解析到任何分片，请确认这是 M3U8 地址。")

    ext = "m4s" if init else "ts"
    seg_dir = out + ".seg"
    state_path = os.path.join(seg_dir, "state.json")
    prepare_seg_dir(seg_dir, state_path, {"url": url, "count": len(segs), "ext": ext})

    try:
        download_segments(segs, init, seg_dir, ext, workers, retries)
        merged, final = merge_segments(seg_dir, len(segs), ext, out)
        if merged:
            shutil.rmtree(seg_dir, ignore_errors=True)
            print("已清理分片缓存。")
        else:
            print("保留分片缓存 %s（安装 ffmpeg 后重新运行可转 MP4）。" % seg_dir)
        return final
    except KeyboardInterrupt:
        print("\n已暂停，已完成分片保留在 %s，再次运行同一命令即可续传。" % seg_dir)
        raise SystemExit(130)


def main():
    ap = argparse.ArgumentParser(description="视频下载：MP4 直链 / M3U8，断点续传，实时进度")
    ap.add_argument("url", help="MP4 直链或 M3U8 地址")
    ap.add_argument("-o", "--output", help="输出文件（默认取 URL 文件名）")
    ap.add_argument("--segments", type=int, default=8, help="M3U8 并发分片数（默认 8）")
    ap.add_argument("--retries", type=int, default=3, help="失败重试次数（默认 3）")
    args = ap.parse_args()

    name = args.url.split("?")[0].rstrip("/").rsplit("/", 1)[-1] or "video"
    out = args.output or name
    if not re.search(r"\.(mp4|ts|mkv|flv)$", out, re.I):
        out += ".mp4"

    if ".m3u8" in args.url.lower():
        final = download_m3u8(args.url, out, args.segments, args.retries)
    else:
        final = download_direct(args.url, out, args.retries)
    print("输出: %s (%s)" % (final, fmt_size(os.path.getsize(final))))


if __name__ == "__main__":
    main()
