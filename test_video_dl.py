# -*- coding: utf-8 -*-
"""video_dl.py 回归测试：MP4 断点续传 + M3U8 各类真实播放列表。

覆盖：直链续传、分片续传、状态校验、AES-128（显式/缺省 IV、密钥轮换、PKCS7）、
EXT-X-MAP 初始化段、EXT-X-BYTERANGE、HEAD 不可用回退、输出扩展名修正。
"""
import hashlib
import json
import os
import random
import shutil
import subprocess
import sys
import tempfile
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

from Crypto.Cipher import AES

HERE = os.path.dirname(os.path.abspath(__file__))
SRC = os.path.join(HERE, "video_dl.py")
PY = sys.executable
ROOT = tempfile.mkdtemp(prefix="fh_dl_test_")
REQUESTS = []
NO_HEAD = set()
results = []


def check(name, ok, detail=""):
    results.append((name, ok))
    print("%s %s %s" % ("PASS" if ok else "FAIL", name, detail))


def sha256(p):
    h = hashlib.sha256()
    with open(p, "rb") as f:
        for b in iter(lambda: f.read(1 << 20), b""):
            h.update(b)
    return h.hexdigest()


def read(p):
    with open(p, "rb") as f:
        return f.read()


def enc(data, key, iv):
    pad = 16 - len(data) % 16
    return AES.new(key, AES.MODE_CBC, iv).encrypt(data + bytes([pad]) * pad)


class Handler(BaseHTTPRequestHandler):
    def log_message(self, *a):
        pass

    def do_HEAD(self):
        REQUESTS.append(("HEAD", self.path))
        if self.path.split("?")[0].lstrip("/") in NO_HEAD:
            self.send_error(405)
            return
        self._serve(head_only=True)

    def do_GET(self):
        REQUESTS.append(("GET", self.path))
        self._serve()

    def _serve(self, head_only=False):
        path = self.path.split("?")[0].lstrip("/")
        fp = os.path.join(ROOT, path)
        if not os.path.isfile(fp):
            self.send_error(404)
            return
        size = os.path.getsize(fp)
        rng = self.headers.get("Range")
        start, end, code = 0, size - 1, 200
        if rng and rng.startswith("bytes="):
            spec = rng.split("=", 1)[1]
            s, _, e = spec.partition("-")
            start = int(s or 0)
            end = int(e) if e else size - 1
            end = min(end, size - 1)
            code = 206
        length = end - start + 1
        self.send_response(code)
        self.send_header("Content-Length", str(length))
        self.send_header("Accept-Ranges", "bytes")
        if code == 206:
            self.send_header("Content-Range", "bytes %d-%d/%d" % (start, end, size))
        self.end_headers()
        if head_only:
            return
        with open(fp, "rb") as f:
            f.seek(start)
            self.wfile.write(f.read(length))


srv = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
threading.Thread(target=srv.serve_forever, daemon=True).start()
port = srv.server_address[1]
base = "http://127.0.0.1:%d/" % port


def run(args):
    return subprocess.run([PY, SRC] + args, capture_output=True, text=True,
                          timeout=180, encoding="utf-8", errors="replace")


def write(name, data):
    with open(os.path.join(ROOT, name), "wb") as f:
        f.write(data)
    return data


def playlist(name, body):
    write(name, body.encode("utf-8"))
    return base + name


try:
    # ---------- MP4 直链 ----------
    data = write("sample.mp4", random.randbytes(5 * 1024 * 1024))
    mp4_hash = hashlib.sha256(data).hexdigest()

    out1 = os.path.join(ROOT, "dl1.mp4")
    r = run([base + "sample.mp4", "-o", out1])
    check("MP4 完整下载", r.returncode == 0 and sha256(out1) == mp4_hash,
          r.stderr.strip().splitlines()[-1:] or "")

    out2 = os.path.join(ROOT, "dl2.mp4")
    write("dl2.mp4.part", data[:2 * 1024 * 1024])
    r = run([base + "sample.mp4", "-o", out2])
    check("MP4 断点续传(预置2MB)", r.returncode == 0 and sha256(out2) == mp4_hash
          and "续传" in r.stdout)

    out3 = os.path.join(ROOT, "dl3.mp4")
    shutil.copy(out1, out3 + ".part")
    r = run([base + "sample.mp4", "-o", out3])
    check("MP4 完整缓存秒完成", r.returncode == 0 and sha256(out3) == mp4_hash)

    # HEAD 不可用时应回退到 GET 探测大小
    NO_HEAD.add("sample.mp4")
    out_head = os.path.join(ROOT, "dl_head.mp4")
    r = run([base + "sample.mp4", "-o", out_head])
    check("HEAD 不可用回退 GET", r.returncode == 0 and sha256(out_head) == mp4_hash)
    NO_HEAD.discard("sample.mp4")

    # ---------- M3U8 基础 ----------
    segs = [random.randbytes(300_000 + i) for i in range(4)]
    for i, s in enumerate(segs):
        write("seg%d.ts" % i, s)
    expect_ts = b"".join(segs)
    pl = playlist("index.m3u8",
                  "#EXTM3U\n#EXT-X-TARGETDURATION:10\n#EXT-X-VERSION:3\n"
                  + "".join("#EXTINF:10.0,\nseg%d.ts\n" % i for i in range(4))
                  + "#EXT-X-ENDLIST\n")

    out4 = os.path.join(ROOT, "dl4.ts")
    r = run([pl, "-o", out4])
    check("M3U8 下载+合并", r.returncode == 0 and read(out4) == expect_ts)

    # 输出名以 .mp4 结尾但只能原始拼接时，应改为 .ts
    out4b = os.path.join(ROOT, "dl4b.mp4")
    r = run([pl, "-o", out4b])
    renamed = os.path.join(ROOT, "dl4b.ts")
    check("原始拼接时修正扩展名", r.returncode == 0 and os.path.exists(renamed)
          and read(renamed) == expect_ts and not os.path.exists(out4b))

    # 分片续传：预置分片 + 匹配的状态文件，且不应重新请求 seg0
    out5 = os.path.join(ROOT, "dl5.ts")
    seg_dir5 = out5 + ".seg"
    os.makedirs(seg_dir5)
    shutil.copy(os.path.join(ROOT, "seg0.ts"), os.path.join(seg_dir5, "00000.ts"))
    with open(os.path.join(seg_dir5, "state.json"), "w", encoding="utf-8") as f:
        json.dump({"url": pl, "count": 4, "ext": "ts"}, f)
    REQUESTS.clear()
    r = run([pl, "-o", out5])
    skipped = not any(p.endswith("/seg0.ts") for _m, p in REQUESTS)
    check("M3U8 分片续传(跳过已完成)", r.returncode == 0 and read(out5) == expect_ts
          and skipped, "seg0 未重新请求: %s" % skipped)

    # 状态文件不匹配（换了 URL）必须清空重下
    out6 = os.path.join(ROOT, "dl6.ts")
    seg_dir6 = out6 + ".seg"
    os.makedirs(seg_dir6)
    write("other0.ts", random.randbytes(1000))
    shutil.copy(os.path.join(ROOT, "other0.ts"), os.path.join(seg_dir6, "00000.ts"))
    with open(os.path.join(seg_dir6, "state.json"), "w", encoding="utf-8") as f:
        json.dump({"url": base + "another.m3u8", "count": 4, "ext": "ts"}, f)
    REQUESTS.clear()
    r = run([pl, "-o", out6])
    check("状态不匹配时清空重下", r.returncode == 0 and read(out6) == expect_ts
          and "不一致" in r.stdout)

    # 无状态文件的残留分片同样清理
    out7 = os.path.join(ROOT, "dl7.ts")
    seg_dir7 = out7 + ".seg"
    os.makedirs(seg_dir7)
    shutil.copy(os.path.join(ROOT, "other0.ts"), os.path.join(seg_dir7, "00000.ts"))
    r = run([pl, "-o", out7])
    check("无状态残留分片被清理", r.returncode == 0 and read(out7) == expect_ts
          and "无状态记录" in r.stdout)

    # ---------- AES-128 ----------
    key = bytes(range(16))
    write("key.bin", key)
    plain = [random.randbytes(5000 + i * 7) for i in range(3)]
    expect_aes = b"".join(plain)

    # 显式 IV
    iv = bytes([9]) * 16
    for i, p in enumerate(plain):
        write("aes%d.ts" % i, enc(p, key, iv))
    pl_aes = playlist("aes.m3u8",
                      '#EXTM3U\n#EXT-X-KEY:METHOD=AES-128,URI="key.bin",IV=0x%s\n'
                      % iv.hex()
                      + "".join("#EXTINF:4.0,\naes%d.ts\n" % i for i in range(3))
                      + "#EXT-X-ENDLIST\n")
    out8 = os.path.join(ROOT, "dl8.ts")
    r = run([pl_aes, "-o", out8])
    check("AES-128 显式 IV 解密", r.returncode == 0 and read(out8) == expect_aes,
          r.stderr.strip().splitlines()[-1:] or "")

    # 缺省 IV：按媒体序号生成 128 位大端 IV
    seq0 = 5
    for i, p in enumerate(plain):
        write("aesb%d.ts" % i, enc(p, key, (seq0 + i).to_bytes(16, "big")))
    pl_aesb = playlist("aesb.m3u8",
                       '#EXTM3U\n#EXT-X-MEDIA-SEQUENCE:%d\n'
                       '#EXT-X-KEY:METHOD=AES-128,URI="key.bin"\n' % seq0
                       + "".join("#EXTINF:4.0,\naesb%d.ts\n" % i for i in range(3))
                       + "#EXT-X-ENDLIST\n")
    out9 = os.path.join(ROOT, "dl9.ts")
    r = run([pl_aesb, "-o", out9])
    check("AES-128 缺省 IV(媒体序号)", r.returncode == 0 and read(out9) == expect_aes)

    # 密钥轮换：前两片用 k1，后一片用 k2
    k1, k2 = bytes(range(16)), bytes(range(16, 32))
    write("k1.bin", k1)
    write("k2.bin", k2)
    iv1, iv2 = bytes([1]) * 16, bytes([2]) * 16
    rot = [random.randbytes(4000), random.randbytes(4100), random.randbytes(4200)]
    write("rot0.ts", enc(rot[0], k1, iv1))
    write("rot1.ts", enc(rot[1], k1, iv1))
    write("rot2.ts", enc(rot[2], k2, iv2))
    pl_rot = playlist("rot.m3u8",
                      '#EXTM3U\n'
                      '#EXT-X-KEY:METHOD=AES-128,URI="k1.bin",IV=0x%s\n' % iv1.hex()
                      + "#EXTINF:4.0,\nrot0.ts\n#EXTINF:4.0,\nrot1.ts\n"
                      + '#EXT-X-KEY:METHOD=AES-128,URI="k2.bin",IV=0x%s\n' % iv2.hex()
                      + "#EXTINF:4.0,\nrot2.ts\n#EXT-X-ENDLIST\n")
    out10 = os.path.join(ROOT, "dl10.ts")
    r = run([pl_rot, "-o", out10])
    check("AES-128 密钥轮换", r.returncode == 0 and read(out10) == b"".join(rot),
          r.stderr.strip().splitlines()[-1:] or "")

    # ---------- EXT-X-MAP（fMP4） ----------
    init_seg = random.randbytes(800)
    fmp4 = [random.randbytes(2000 + i) for i in range(2)]
    write("init.mp4", init_seg)
    for i, s in enumerate(fmp4):
        write("f%d.m4s" % i, s)
    pl_map = playlist("map.m3u8",
                      '#EXTM3U\n#EXT-X-MAP:URI="init.mp4"\n'
                      + "".join("#EXTINF:4.0,\nf%d.m4s\n" % i for i in range(2))
                      + "#EXT-X-ENDLIST\n")
    out11 = os.path.join(ROOT, "dl11.mp4")
    r = run([pl_map, "-o", out11])
    final11 = out11 if os.path.exists(out11) else os.path.join(ROOT, "dl11.ts")
    check("EXT-X-MAP 初始化段前置", r.returncode == 0 and os.path.exists(final11)
          and read(final11) == init_seg + b"".join(fmp4),
          r.stderr.strip().splitlines()[-1:] or "")

    # ---------- EXT-X-BYTERANGE ----------
    big = random.randbytes(4000)
    write("big.ts", big)
    pl_br = playlist("br.m3u8",
                     "#EXTM3U\n"
                     "#EXT-X-BYTERANGE:1000@0\n#EXTINF:4.0,\nbig.ts\n"
                     "#EXT-X-BYTERANGE:1000\n#EXTINF:4.0,\nbig.ts\n"
                     "#EXT-X-BYTERANGE:1000\n#EXTINF:4.0,\nbig.ts\n"
                     "#EXT-X-BYTERANGE:1000\n#EXTINF:4.0,\nbig.ts\n"
                     "#EXT-X-ENDLIST\n")
    out12 = os.path.join(ROOT, "dl12.ts")
    r = run([pl_br, "-o", out12])
    check("EXT-X-BYTERANGE(含缺省偏移)", r.returncode == 0 and read(out12) == big,
          r.stderr.strip().splitlines()[-1:] or "")
finally:
    srv.shutdown()
    shutil.rmtree(ROOT, ignore_errors=True)

print()
bad = [n for n, ok in results if not ok]
print("RESULT: %s (%d/%d 通过)" % ("ALL_PASS" if not bad else "FAILED " + str(bad),
                                  len(results) - len(bad), len(results)))
sys.exit(1 if bad else 0)
