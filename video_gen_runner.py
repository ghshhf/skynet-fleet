"""安卓/节点视频生成 runner：把 video.gen 能力落到「视频后端」。

与 image_gen_runner 同构——把「怎么出视频」和「协议/参数」解耦。

演进（三天三版，每版都是被实测推翻才改的）：

① 最初：手机算力（Mali-G925 / 11GB）跑**扩散视频模型**（AnimateDiff 一类）
   撑不住，所以只用 ffmpeg 出占位片。
② 2026-10-30 上午：**手机能出真视频了** —— 不跑视频扩散模型，拿 SD1.5 做逐帧
   img2img 链（算力需求和单张出图同量级）。512×512/12 步 2.7s/帧。
③ 2026-10-30 晚上：**②的画面是错的**（观感抽搐、无目的漂移、越走越糊），
   根因是「时间轴根本不存在」——fps 只是编码参数，运动幅度全靠模型自由发挥。
   改成 `fleet/motion.py` 的「稀疏关键帧 + 几何运镜 + 合成播放帧」：
     · 关键帧先按运镜 warp，再喂 img2img（运动精确，模型只补细节）
     · 播放帧用关键帧 warp + 交叉淡化合成，**不调模型**
   定量对照（同 prompt/seed/模型，2 秒）：旧做法帧间差 12.33、新做法 3.36~2.15，
   旧做法画面在无目的地漂移，新做法是稳定推近。详见 localdream_backend 的 docstring。

后端优先级（_default_backend）：local-dream 直驱/App（手机 NPU，真画面）
> diffusion_backend 自动选路（天玑 LiteRT NPU / MNN CPU）
> CLI/ffmpeg（占位）。
"""
import os
import shutil
import subprocess


# ---------------------------------------------------------------------------
# local-dream（手机 QNN NPU）帧链后端
# ---------------------------------------------------------------------------

# unet.bin 按分辨率切过 patch（1024.patch / 768.patch / 1024x768.patch …），
# 落到表外尺寸手机侧会静默回退 512，出来的全是彩色噪声。这里先挡住。
# 静态形状闸与 diffusion_backend 共用一份，避免两套白名单漂移。
try:
    from diffusion_backend import FRAME_SIZES
except Exception:
    FRAME_SIZES = {
        (512, 512), (768, 768), (1024, 1024),
        (768, 512), (512, 768), (1024, 768), (768, 1024),
    }


def _parse_wh(size):
    from diffusion_backend import parse_size
    return parse_size(size)


def _need_pil():
    try:
        from PIL import Image  # noqa: F401
    except Exception as e:
        raise RuntimeError(
            f"视频后端需要 pillow（帧稳定与编码都用它）：pip install pillow（{e}）")


def _color_match(im, ref):
    import numpy as np
    from PIL import Image
    a = np.asarray(im, dtype=np.float32)
    r = np.asarray(ref, dtype=np.float32)
    ma, sa = a.mean(axis=(0, 1)), a.std(axis=(0, 1)) + 1e-6
    mr, sr = r.mean(axis=(0, 1)), r.std(axis=(0, 1)) + 1e-6
    out = (a - ma) / sa * sr + mr
    return Image.fromarray(np.clip(out, 0, 255).astype("uint8"))


def _edge(im):
    from PIL import ImageFilter, ImageStat
    return ImageStat.Stat(im.convert("L").filter(ImageFilter.FIND_EDGES)).mean[0]


def _sharpen_to(im, target, cap=180):
    from PIL import ImageFilter
    cur = _edge(im)
    if cur >= target or target <= 0:
        return im
    percent = min(cap, int((target / max(cur, 1e-3) - 1.0) * 130))
    if percent <= 0:
        return im
    return im.filter(ImageFilter.UnsharpMask(radius=1.4, percent=percent, threshold=3))


def _ffmpeg():
    ff = os.environ.get("FLEET_FFMPEG") or shutil.which("ffmpeg") or ""
    if ff and os.path.isfile(ff):
        return ff
    try:
        import imageio_ffmpeg
        return imageio_ffmpeg.get_ffmpeg_exe()
    except Exception:
        return ""


def _encode_mp4(frame_dir, total, fps, out_path):
    ff = _ffmpeg()
    if not ff:
        raise RuntimeError("编 mp4 需要 ffmpeg：设 FLEET_FFMPEG 或 pip install imageio-ffmpeg")
    cmd = [ff, "-y", "-framerate", str(int(fps)),
           "-i", os.path.join(frame_dir, "f_%04d.png"),
           "-c:v", "libx264", "-pix_fmt", "yuv420p", "-crf", "20",
           "-movflags", "+faststart", out_path]
    proc = subprocess.run(cmd, capture_output=True, text=True,
                          encoding="utf-8", errors="replace", timeout=600)
    if proc.returncode != 0 or not os.path.isfile(out_path):
        tail = (proc.stderr or "").strip().splitlines()[-2:]
        raise RuntimeError(f"ffmpeg 编码失败（rc={proc.returncode}）：{tail}")
    return out_path


def localdream_backend(prompt, duration=3, fps=24, size="512x512", seed=-1, model=None,
                       out_dir=None, denoise=0.28, steps=12, stabilize=True,
                       anchor=0.0, motion="push_in", gen_fps=6,
                       prompts=None, encode=True, on_frame=None, timeout=1800,
                       backend=None, on_progress=None):
    """手机 NPU 出视频：**稀疏关键帧 + 运镜合成**，不是逐帧重画。

    ## 和上午那版（逐帧 img2img 链）的区别，以及为什么必须改

    上午那版是「每一帧都把上一帧丢进 img2img，seed+i，denoise 0.35」，然后按
    fps 码片。它看起来抽搐、缓慢变形、越走越糊，根因是**时间轴根本不存在**：
      - 运动幅度由模型自由发挥，fps 只是编码参数 —— 12fps / 24fps 出来的
        运动速度一模一样，只改播放快慢；
      - 帧之间没有几何联系，模型每帧重新「猜」一次画面，就是在抖；
      - 想让镜头推近，没有任何可控的旋钮。

    现在分成两层（见 `fleet/motion.py` 的分析）：
      ① **关键帧**（gen_fps，默认 6/秒）—— 模型生成，但输入**先按运镜 warp 过**：
         `src = warp(上一关键帧, cam_{i-1} → cam_i, pad)`，denoise 保持低值。
         运动由几何精确决定，模型只补细节。这就是 Deforum 2D 模式的做法
         （`helpers/animation.py:184-213`），把 cv2.warpPerspective 换成 PIL affine。
      ② **播放帧**（fps，默认 24/秒）—— 不再调模型，用关键帧 warp + 交叉淡化合成：
         `P(t) = lerp(warp(K[i], cam_i→cam_t), warp(K[i+1], cam_{i+1}→cam_t), smoothstep(p))`
         两个候选都被推到**同一个 t 时刻视角**，像素几乎对齐，所以混合不重影。

    ⇒ 播放帧率是「免费」的，只有关键帧花算力。3 秒片 = 19 张关键帧（约 51 秒）
      铺成 72 帧 24fps，而不是 72 次生成。

    ## 为什么还留着 stabilize
    VAE roundtrip 每帧编解码一次、CFG 采样偏好压暗部，这两个累积病在关键帧层面
    依然存在（实测 12 帧：边缘 21.6→9.95、亮度 88→33）。稳定器把每个关键帧的
    颜色/亮度对齐首帧、锐度补回首帧水平，不是给「抖动」打补丁。

    ## 参数
    prompt     主提示词
    duration   时长（秒）
    fps        **播放**帧率（24 电影感 / 30 短视频）
    gen_fps    **关键帧**密度（每秒钟生成几张）。越大越贵越细腻，6 是好起点
    motion     运镜：预设名（push_in/pull_out/pan_left/pan_right/tilt_up/tilt_down/
               dolly/sway/orbit/none）或一个 motion.Track 实例
    prompts    [(t_sec, prompt), ...] 提示词时间表（Deforum 的 prompt travel）：
               到点的关键帧换词，并且**在该点附近自动抬高 denoise** 让画面真的变，
               其余时刻保持低 denoise —— 只在需要内容变化处重绘，而不是每帧抖
    denoise    关键帧 img2img 强度基线（默认 0.28，偏低，运动交给 warp）

    encode=False 时**不编 mp4**（返回 ("", 帧目录)）—— 分镜层要拿到播放帧再
    做画布适配、字幕、转场，编一遍再解一遍纯属浪费。

    backend: 可注入任意 DiffusionBackend（一天玑 LiteRT / MNN CPU 等），把
    「调一次生成一张关键帧」抽象成 backend.generate(...)；默认仍走已验证的
    local-dream SSE 帧链，零回归。稳定器/运镜/播放帧/质量闸全部保留。

    返回 (mp4 路径, 帧目录)。帧目录里 `kf_*.png` 是关键帧、`f_*.png` 是播放帧。
    未配置/手机不可达一律抛 RuntimeError 说清原因。
    """
    import base64 as _b
    import io as _io
    import time as _t

    import image_gen_runner as ig
    from PIL import Image

    try:
        from fleet import motion as mo
    except Exception:  # 单文件直跑（sys.path 只到 fleet/）
        import motion as mo

    _need_pil()
    if backend is None:
        host, ctl, gen, opener, _direct = ig._ld_handshake()

    w, h = _parse_wh(size)
    try:
        fps = max(1, min(60, int(fps)))
    except (TypeError, ValueError):
        fps = 24
    try:
        gen_fps = float(gen_fps)
    except (TypeError, ValueError):
        gen_fps = 6.0
    gen_fps = max(0.5, min(float(fps), gen_fps))
    try:
        duration = float(duration)
    except (TypeError, ValueError):
        duration = 3.0

    if isinstance(motion, mo.Track):
        track = motion
    else:
        try:
            track = mo.Track(motion or "none")
        except ValueError as e:
            raise RuntimeError(str(e))
    ktimes = mo.key_times(duration, gen_fps)
    dur = ktimes[-1]
    pad_ratio = mo.pad_for(track, dur)

    try:
        seed = int(seed)
    except (TypeError, ValueError):
        seed = -1
    base_seed = seed if seed >= 0 else int(_t.time()) % 1000000

    if backend is None:
        ig._ld_ensure_model(opener, host, ctl, model, w, h)
        ig._ld_wait_health(opener, host, gen)

    out_dir = out_dir or os.environ.get("FLEET_VIDEO_OUT") or os.path.join(
        os.path.expanduser("~"), ".fleet", "video_out")
    tag = "ld_%d" % (int(_t.time() * 1000))
    frame_dir = os.path.join(out_dir, tag)
    os.makedirs(frame_dir, exist_ok=True)

    # 提示词时间表先排序、规整
    table = []
    for it in (prompts or []):
        try:
            table.append((float(it[0]), str(it[1])))
        except (TypeError, ValueError, IndexError):
            continue
    table.sort(key=lambda r: r[0])

    def _prompt_at(t):
        cur = prompt
        for pt, p in table:
            if t >= pt - 1e-9:
                cur = p
        return cur

    def _denoise_at(t):
        dn = float(denoise)
        if table:
            # 换词点附近抬强度，让内容真变；其余时刻保持低强度不抖
            half = 0.5 / max(gen_fps, 1e-6)
            for pt, _p in table:
                if pt <= 0:
                    continue
                if abs(t - pt) <= half:
                    return max(dn, min(0.62, dn * 1.9))
        return dn

    neg = ("lowres, bad anatomy, worst face, extra fingers, missing fingers, "
           "blurry, watermark, text, signature")

    if backend is None:
        def _gen_keyframe(payload, src_b64):
            img_b64, _meta = ig._ld_stream_generate(
                opener, f"http://{host}:{gen}/generate", payload, timeout,
                on_progress=on_progress)
            return _b.b64decode(img_b64)
    else:
        def _gen_keyframe(payload, src_b64):
            """一次生成一张关键帧：统一走 DiffusionBackend.generate。"""
            res = backend.generate(
                payload["prompt"], neg=payload["negative_prompt"],
                size=f"{w}x{h}", steps=payload["steps"], cfg=payload["cfg"],
                seed=payload["seed"], model=model, image=src_b64,
                denoise=payload.get("denoise_strength"), on_progress=on_progress)
            blob = b""
            if isinstance(res, dict):
                if not res.get("ok", True):
                    raise RuntimeError(
                        f"扩散后端 {getattr(backend, 'name', type(backend).__name__)} "
                        f"出帧失败：{res.get('err') or '未知'}")
                blob = res.get("bytes") or b""
                if not blob and res.get("path"):
                    with open(res["path"], "rb") as f:
                        blob = f.read()
            elif isinstance(res, (bytes, bytearray)):
                blob = bytes(res)
            elif isinstance(res, str) and os.path.isfile(res):
                with open(res, "rb") as f:
                    blob = f.read()
            else:
                raise RuntimeError(f"扩散后端返回了无法识别的结果：{type(res).__name__}")
            if not blob:
                raise RuntimeError("扩散后端返回空图像，不交空")
            return blob

    kframes = []
    ref = None
    ref_edge = 0.0
    prev_img = None
    prev_cam = None
    for i, t in enumerate(ktimes):
        cam = track.at(t, dur)
        # 步骤分层：首帧要把画面「定调」，用全步数；后续是低 denoise 的
        # img2img，只走 28% 左右的采样轨迹，再给全步数纯属烧时间（实测
        # 512x768 全步数 9.0s / 六五折后 ~5.5s，画质肉眼看不出差别）。
        # 例外：提示词切换点画面要真重绘，那里给回全步数。
        use_steps = int(steps)
        if i > 0:
            use_steps = max(6, int(round(int(steps) * 0.65)))
            if table and _denoise_at(t) > float(denoise) * 1.2:
                use_steps = int(steps)
        payload = {
            "prompt": _prompt_at(t),
            "negative_prompt": neg,
            "steps": use_steps,
            "cfg": 7.0,
            "width": w,
            "height": h,
            "output_format": "png",
            "show_diffusion_process": False,
            "seed": base_seed + i,
        }
        src_b64 = None
        if i > 0 and prev_img is not None:
            # ★ 这一步是全部差别所在：先把上一关键帧按运镜推到当前视角，再喂模型。
            src = mo.warp(prev_img, prev_cam, cam, (w, h), pad_ratio)
            buf = _io.BytesIO()
            src.save(buf, format="PNG")
            src_b64 = _b.b64encode(buf.getvalue()).decode()
            payload["image"] = src_b64
            payload["denoise_strength"] = _denoise_at(t)

        im = Image.open(_io.BytesIO(_gen_keyframe(payload, src_b64))).convert("RGB")
        if stabilize:
            if ref is None:
                ref, ref_edge = im, _edge(im)
            else:
                im = _color_match(im, ref)
                im = _sharpen_to(im, ref_edge)
        im.save(os.path.join(frame_dir, "kf_%04d.png" % i))
        kframes.append(im)
        prev_img, prev_cam = im, cam
        if on_frame:
            try:
                on_frame(i, len(ktimes), t)
            except Exception:
                pass

    if len(kframes) < 2:
        raise RuntimeError(f"只出了 {len(kframes)} 张关键帧，凑不成视频")

    # 关键帧 → 播放帧（不调模型，纯几何合成）
    made, used_pad = mo.render_playback(
        kframes, ktimes, track, dur, fps, out_dir=frame_dir, prefix="f",
        pad_ratio=pad_ratio, ref_size=(w, h))

    mp4 = ""
    if encode:
        mp4 = os.path.join(out_dir, tag + ".mp4")
        _encode_mp4(frame_dir, len(made), fps, mp4)
    # 记账：这次到底花了多少次生成 / 出片多长，别靠估
    try:
        with open(os.path.join(frame_dir, "plan.json"), "w", encoding="utf-8") as f:
            import json as _js
            _js.dump({
                "duration": round(dur, 4), "gen_fps": gen_fps, "play_fps": fps,
                "keyframes": len(kframes), "playframes": len(made),
                "motion": repr(track), "pad_ratio": round(used_pad, 4),
                "size": [w, h], "denoise": denoise,
                "prompts": table,
            }, f, ensure_ascii=False, indent=2)
    except Exception:
        pass
    return mp4, frame_dir


def _localdream_ready():
    """App 控制口（FLEET_LOCAL_DREAM）或 adb 直驱引擎（FLEET_LOCAL_DREAM_ENGINE）任一就绪。"""
    if (os.environ.get("FLEET_LOCAL_DREAM") or "").strip():
        return True
    try:
        from fleet import engine as _eng
        return bool(_eng.enabled())
    except Exception:
        return False


def _is_diffusion_backend(obj):
    return (callable(getattr(obj, "generate", None))
            and callable(getattr(obj, "capabilities", None))
            and callable(getattr(obj, "probe", None)))


def _as_video_fn(backend):
    """把注入的 DiffusionBackend 适配成 run() 的视频后端签名。"""
    if backend is None or not _is_diffusion_backend(backend):
        return backend

    def _fn(prompt, duration, fps, size, seed, model, **kw):
        path, _frames = localdream_backend(
            prompt, duration=duration, fps=fps, size=size, seed=seed,
            model=model, backend=backend, **kw)
        return path
    _fn.__name__ = "video_diffusion_backend"
    return _fn


# 默认后端：没配环境变量就视为「这个节点没接视频后端」。
# 与 image_gen_runner 同一纪律——未配置时 run() 明确报错，不静默交空。
def pc_video_backend(prompt, duration=3, fps=24, size="512x512", seed=-1, model=None,
                      out_dir=None, timeout=300):
    """PC 侧视频生成：优先用 FLEET_VIDEO_CLI，否则用 ffmpeg 生成占位短视频。"""
    import os as _os, subprocess as _sp, shutil as _sh, time as _t
    cli = os.environ.get("FLEET_VIDEO_CLI") or ""
    out_dir = out_dir or os.environ.get("FLEET_VIDEO_OUT") or _os.path.join(
        _os.path.expanduser("~/.fleet"), "video_out")
    _os.makedirs(out_dir, exist_ok=True)
    out_path = _os.path.join(out_dir, f"video_{int(_t.time()*1000)}.mp4")
    w, h = (size or "512x512").lower().split("x") if "x" in (size or "") else ("512", "512")

    if cli and _os.path.isfile(cli):
        cmd = [cli, "--prompt", prompt, "--duration", str(duration), "--fps", str(fps),
               "--width", str(w), "--height", str(h), "--out", out_path]
        if seed is not None and int(seed) >= 0:
            cmd += ["--seed", str(seed)]
        if model:
            cmd += ["--model", model]
        try:
            proc = _sp.run(cmd, capture_output=True, text=True,
                           encoding="utf-8", errors="replace", timeout=timeout)
        except Exception as e:
            raise RuntimeError(f"视频 CLI 执行失败：{type(e).__name__}: {e}")
        if proc.returncode != 0 or not _os.path.isfile(out_path):
            raise RuntimeError(f"视频 CLI 失败（rc={proc.returncode}）：{(proc.stderr or proc.stdout or '').strip()[:300]}")
        return out_path

    ff = _ffmpeg()
    if not ff:
        raise RuntimeError("视频后端未配置：设 FLEET_VIDEO_CLI 或安装 ffmpeg（FLEET_FFMPEG）")
    safe_prompt = "".join(ch for ch in prompt[:40] if ch not in (chr(92), chr(39), chr(58)))
    cmd = [ff, "-y", "-f", "lavfi", "-i", f"color=c=black:s={w}x{h}:r={fps}:d={duration}",
           "-vf", f"drawtext=text='{safe_prompt}':fontcolor=white:fontsize=24:x=(w-text_w)/2:y=(h-text_h)/2:expansion=none",
           "-c:v", "libx264", "-pix_fmt", "yuv420p", out_path]
    try:
        proc = _sp.run(cmd, capture_output=True, text=True,
                       encoding="utf-8", errors="replace", timeout=timeout)
    except Exception as e:
        raise RuntimeError(f"ffmpeg 执行失败：{type(e).__name__}: {e}")
    if proc.returncode != 0 or not _os.path.isfile(out_path):
        raise RuntimeError(f"ffmpeg 生成失败（rc={proc.returncode}）：{(proc.stderr or '').strip()[:300]}")
    return out_path


def _default_backend(prompt, duration, fps, size, seed, model, **kw):
    want = (os.environ.get("FLEET_VIDEO_BACKEND") or "").strip()
    if want:
        try:
            from diffusion_backend import backend_for, normalize_name
        except Exception as e:
            raise RuntimeError(f"视频后端层加载失败：{type(e).__name__}: {e}")
        want_name = normalize_name(want)
        if not want_name and want.lower() != "auto":
            raise RuntimeError(
                f"FLEET_VIDEO_BACKEND={want!r} 不是本地后端；"
                "可选：localdream / localdream_direct / litert_npu / mnn_cpu / auto")
        if want.lower() == "auto" and _localdream_ready():
            # 直驱/App 已经就绪，走已验证帧链，不必再付 smoke 成本
            path, _frames = localdream_backend(
                prompt, duration, fps, size, seed, model, **kw)
            return path
        if want_name == "localdream_direct":
            if _localdream_ready():
                path, _frames = localdream_backend(
                    prompt, duration, fps, size, seed, model, **kw)
                return path
            raise RuntimeError(
                "FLEET_VIDEO_BACKEND=localdream_direct 但直驱未就绪："
                "设 FLEET_LOCAL_DREAM_ENGINE=<手机IP>:8082 或 FLEET_LOCAL_DREAM=<手机IP>；"
                "不静默降级为占位片")
        # 点名 litert_npu / mnn_cpu（或 auto 无直驱）→ 三层探测自动选路，不串写环境变量
        db = backend_for(force=bool(want_name))
        if want_name and db.name != want_name:
            raise RuntimeError(
                f"点名的 {want_name} 未通过三层探测（实际选中 {db.name}）；"
                "不静默换后端或出占位片")
        path, _frames = localdream_backend(
            prompt, duration, fps, size, seed, model, backend=db, **kw)
        return path
    # 手机 NPU 帧链是真画面，占位片是黑底打字，先给真画面。
    if _localdream_ready():
        path, _frames = localdream_backend(
            prompt, duration, fps, size, seed, model, **kw)
        return path
    if os.environ.get("FLEET_VIDEO_CLI") or _ffmpeg():
        return pc_video_backend(prompt, duration, fps, size, seed, model)
    raise RuntimeError(
        "video.gen 后端未配置：设 FLEET_LOCAL_DREAM=<手机IP> 或 "
        "FLEET_LOCAL_DREAM_ENGINE=<手机IP>:8082 走手机 NPU 帧链（真画面），"
        "或设 FLEET_VIDEO_CLI / 装 ffmpeg（只能出占位片）")


# ---------------------------------------------------------------------------
# 远端路由钩子（预留）：把任务经指定 relay/桥派到能跑视频的节点。
# 这里只定义契约，实际落地依赖 android_bridge / relay 通道，先留空不静默。
# ---------------------------------------------------------------------------

def _accepts_kw(fn):
    """后端是否吃得下帧链参数。别用「试调用再 catch TypeError」——
    后端内部真抛 TypeError 时会被误当成签名不匹配，悄悄吞掉一个真错误。"""
    return _fn_accepts(fn, "denoise")


def _fn_accepts(fn, name):
    """fn 吃不吃这个关键字参数（有 **kwargs 也算吃）。"""
    import inspect
    try:
        sig = inspect.signature(fn)
    except (TypeError, ValueError):
        return True
    for p in sig.parameters.values():
        if p.kind is p.VAR_KEYWORD:
            return True
    return name in sig.parameters


def run(prompt, duration=3, fps=24, size="512x512", seed=-1, model=None,
        backend=None, denoise=0.28, steps=12, stabilize=True, anchor=0.0,
        motion="push_in", gen_fps=6, prompts=None):
    """出一段视频。

    返回 {"ok": bool, "path": str, "err": str}。

    backend: 可注入函数或 DiffusionBackend 实例；默认 _default_backend：
      手机 NPU 稀疏关键帧 + 运镜合成（FLEET_LOCAL_DREAM / FLEET_LOCAL_DREAM_ENGINE）
      > diffusion_backend 自动选路（FLEET_VIDEO_BACKEND=litert_npu/mnn_cpu/auto）
      > PC CLI/ffmpeg 占位片。

    fps 是**播放**帧率，gen_fps 是**关键帧**密度，两者分开 —— 详见
    `localdream_backend` 的说明。motion 是运镜预设名或 motion.Track。

    任何异常都不外抛——能力未接好就如实说「未配置」，不交空。
    """
    prompt = (prompt or "").strip()
    if not prompt:
        return {"ok": False, "path": "", "err": "prompt 不能为空"}
    try:
        try:
            duration = float(duration)
        except (TypeError, ValueError):
            duration = 3.0
        try:
            fps = int(fps)
        except (TypeError, ValueError):
            fps = 24
        try:
            seed = int(seed)
        except (TypeError, ValueError):
            seed = -1
        fn = _as_video_fn(backend) if backend is not None else _default_backend
        # 按参数名逐个投喂：后端不接受某个参数就不传，而不是一刀切「全传或全不传」。
        # 这样给老后端塞新旋钮（motion / gen_fps）不会把它打死。
        kw = {}
        for name, val in (("out_dir", None), ("denoise", denoise), ("steps", steps),
                          ("stabilize", stabilize), ("anchor", anchor),
                          ("motion", motion), ("gen_fps", gen_fps),
                          ("prompts", prompts)):
            if val is None or not _fn_accepts(fn, name):
                continue
            kw[name] = val
        path = fn(prompt, duration, fps, size, seed, model, **kw)
        return {"ok": True, "path": path, "err": ""}
    except Exception as e:
        return {"ok": False, "path": "", "err": f"{type(e).__name__}: {e}"}


# ---------------------------------------------------------------------------
# 自测：python video_gen_runner.py --selftest
#
# 不起真机。用两个本地 HTTP 服务冒充手机的 8808 / 8081，把
# /info -> /status -> /select -> /generate(SSE) -> 帧链 -> mp4 整条链路真跑一遍。
# 假服务端故意让每帧都更暗，用来锁死稳定器的行为：开稳定器亮度要回来，
# 关掉就必须看得出在变黑。这样「稳定器到底有没有接上」不靠肉眼判断。
# ---------------------------------------------------------------------------

def _selftest_diffusion(tmp, frame_png, check, section):
    """扩散后端 + 三层探测的离线断言（mock adb / mock HTTP，不碰真机）。"""
    import base64 as _b
    import io
    import json as _j
    import threading
    from http.server import BaseHTTPRequestHandler, HTTPServer

    import diffusion_backend as db
    import image_gen_runner as ig
    from PIL import Image

    qnn_props = {"ro.board.platform": "taro", "ro.chipname": "SM8650",
                 "ro.product.model": "SM8650-Phone", "ro.gpu": "Adreno 750"}
    mtk_props = {"ro.board.platform": "mt6991", "ro.chipname": "MT6991",
                 "ro.product.model": "Dimensity-Phone", "ro.gpu": "Mali-G925", "_sdk": True}
    qnn_libs = "libQnnHtp.so\nlibQnnHtpSkel.so\nlibQnnSystem.so\nlibMNN.so\n"
    mtk_libs = "liblitert_runtime.so\nlibMNN.so\n"

    def make_sh(props, libs=""):
        def sh(*args, **kw):
            if len(args) >= 3 and args[1] == "getprop":
                return 0, props.get(args[2], "") + "\n", ""
            if "pm" in args and "packages" in args:
                return 0, ("package:ai-edge-litert-sdk-mediatek\n"
                           if props.get("_sdk") else ""), ""
            if "ls" in args:
                return (0, libs, "") if libs else (1, "", "No such file")
            if "which" in args:
                return 1, "", ""
            return 0, "", ""
        return sh

    db_smoke_png = io.BytesIO()
    Image.effect_noise((256, 256), 45.0).convert("RGB").save(db_smoke_png, format="PNG")
    db_smoke_png = db_smoke_png.getvalue()

    class FakeDB(db.DiffusionBackend):
        name = "fake"
        calls = []
        def __init__(self, png=None, err="", name="fake"):
            self.png, self.err, self.name = png or db_smoke_png, err, name
        def generate(self, prompt, neg="", size="512x512", steps=20, cfg=7.0, seed=-1,
                     model=None, image=None, denoise=None, on_progress=None):
            self.calls.append((size, image, denoise))
            if self.err:
                return {"ok": False, "err": self.err, "backend": self.name}
            return {"ok": True, "bytes": self.png, "backend": self.name, "ms": 1}

    section("三层探测分级 / capability.json 缓存")
    cache = os.path.join(tmp, "capability.json")
    p = db.CapabilityProbe("q", adb_sh=make_sh(qnn_props, qnn_libs), cache_path=cache,
                           backends={"localdream_direct": FakeDB(name="localdream_direct")})
    d = p.detect()
    check(d["vendor"] == "qualcomm", "① taro/sm8650 判 qualcomm（不写死机型）")
    check(d["runtimes"]["qnn"] and d["runtimes"]["vulkan"],
          "② libQnnHtp* + libQnnSystem.so + ro.gpu 齐备")
    check(d["selected"] == "localdream_direct" and d["smoke"]["steps"] == 2,
          "③ 256x256/2 步 smoke 通过才晋级后端")
    check(os.path.isfile(cache), "结果缓存 capability.json")
    check(db.CapabilityProbe("q", adb_sh=make_sh(qnn_props, qnn_libs),
                             cache_path=cache).detect()["source"] == "cache",
          "二次探测命中缓存，不重复 smoke")
    check(db.CapabilityProbe("q", adb_sh=make_sh(qnn_props, qnn_libs),
                             cache_path=cache).detect(force=True)["source"] == "probe",
          "force=True 跳过缓存重探")
    p_m = db.CapabilityProbe("m", adb_sh=make_sh(mtk_props, mtk_libs), cache_path=cache,
                             runners={"litert_npu": FakeDB(name="litert_npu").generate})
    d_m = p_m.detect()
    check(d_m["vendor"] == "mediatek" and d_m["runtimes"]["litert_npu"]
          and d_m["selected"] == "litert_npu", "天玑 mt6991 + liblitert + SDK -> litert_npu")

    section("backend_for 自动选路 / smoke 失败降级 / 环境变量覆盖")
    check(isinstance(db.backend_for(probe={"selected": "litert_npu"}), db.LiteRTNpuBackend),
          "backend_for 按探测结果选 LiteRTNpuBackend")
    check("ai-edge-litert-sdk-mediatek" in db.LiteRTNpuBackend().generate("x")["err"],
          "LiteRT 未装 runner -> 可读错误，不静默占位")
    check("MNN" in db.MnnCpuBackend().generate("x")["err"],
          "MNN CPU 未装 runner -> 可读错误")
    solid = io.BytesIO()
    Image.new("RGB", (256, 256), (9, 9, 9)).save(solid, format="PNG")
    bad = FakeDB(png=solid.getvalue(), name="litert_npu")
    fb = FakeDB(name="mnn_cpu")
    p_fb = db.CapabilityProbe("fb", adb_sh=make_sh(mtk_props, mtk_libs),
                              cache_path=os.path.join(tmp, "fb.json"),
                              backends={"litert_npu": bad, "mnn_cpu": fb})
    d_fb = p_fb.detect()
    check(d_fb["selected"] == "mnn_cpu" and "纯色" in " ".join(d_fb["failures"]),
          "LiteRT smoke 出纯色 -> 拦下并回退 mnn_cpu")
    check(isinstance(db.backend_for(probe=p_fb), db.MnnCpuBackend),
          "backend_for 跟随降级结果")
    p_err = db.CapabilityProbe("e", adb_sh=make_sh(qnn_props, qnn_libs),
                               cache_path=os.path.join(tmp, "e.json"),
                               backends={"localdream_direct": FakeDB(err="QNN failed")})
    check(p_err.detect()["selected"] == "", "smoke 报错 -> 不晋级任何后端")
    os.environ["FLEET_SD_BACKEND"] = "mnn_cpu"
    try:
        check(isinstance(db.backend_for(), db.MnnCpuBackend)
              and db.CapabilityProbe("x").detect()["source"] == "env",
              "FLEET_SD_BACKEND 覆盖探测结果")
    finally:
        os.environ.pop("FLEET_SD_BACKEND", None)

    section("img2img payload + 逐帧回调（mock HTTP）")
    seen, prog_img, prog_eng = {}, [], []
    class GenH(BaseHTTPRequestHandler):
        def log_message(self, *a):
            pass
        def do_GET(self):
            body = b"{}"
            self.send_response(200 if self.path == "/health" else 404)
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)
        def do_POST(self):
            n = int(self.headers.get("Content-Length") or 0)
            seen.update(_j.loads(self.rfile.read(n) or b"{}"))
            self.send_response(200)
            self.send_header("Content-Type", "text/event-stream")
            self.end_headers()
            self.wfile.write(("event: progress\ndata: %s\n\n"
                              % _j.dumps({"type": "progress", "step": 1})).encode())
            self.wfile.write(("event: complete\ndata: %s\n\n"
                              % _j.dumps({"type": "complete", "image": frame_png(0),
                                          "format": "png", "seed": 42})).encode())
    srv = HTTPServer(("127.0.0.1", 0), GenH)
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    gport = srv.server_address[1]
    try:
        os.environ["FLEET_LOCAL_DREAM_ENGINE"] = "127.0.0.1:%d" % gport
        os.environ["FLEET_SD_OUT"] = tmp
        from fleet import engine as _eng
        old_enabled, old_start = _eng.enabled, _eng.start
        _eng.enabled = lambda: True
        _eng.start = lambda *a, **kw: {"ok": True, "model": "fake"}
        try:
            img_path = ig.localdream_backend(
                "a cat", image=db_smoke_png, denoise=0.28, steps=4,
                on_progress=prog_img.append)
        finally:
            _eng.enabled, _eng.start = old_enabled, old_start
        check(os.path.isfile(img_path) and seen.get("image") == _b.b64encode(db_smoke_png).decode(),
              "image 以 base64 PNG 进入 /generate payload")
        check(seen.get("denoise_strength") == 0.28 and len(prog_img) == 1,
              "denoise_strength 透传 + on_progress 收到 progress 事件")
        seen.clear()
        raw, meta = _eng.generate("a cat", image="aGVsbG8=", denoise_strength=0.3,
                                  on_progress=prog_eng.append)
        check(raw and seen.get("image") == "aGVsbG8="
              and seen.get("denoise_strength") == 0.3 and len(prog_eng) == 1,
              "engine.generate 支持 img2img 字段与逐帧回调")
    finally:
        srv.shutdown()


def _selftest():
    import base64 as _b
    import io
    import json as _j
    import tempfile
    import threading
    from http.server import BaseHTTPRequestHandler, HTTPServer

    tally = {"ok": 0, "bad": 0}

    def check(cond, msg):
        if cond:
            tally["ok"] += 1
            print("  [ok]", msg)
        else:
            tally["bad"] += 1
            print("  [!!]", msg)

    def section(t):
        print("\n[" + t + "]")

    try:
        import numpy as np
        from PIL import Image, ImageStat
    except Exception as e:
        print(f"  [!!] 缺 pillow/numpy，帧链无法自测：{e}")
        print("\nFAILED  0 passed, 1 failed")
        return 1

    st = {"serving": None, "state": "idle", "width": None, "height": None,
          "selects": 0, "calls": 0, "seen_images": 0, "payload": None,
          "in_diffs": []}

    def frame_png(idx):
        """第 idx 帧：整幅变暗 + 细噪声（保证边缘密度不为 0，稳定器才有得算）。"""
        lum = max(24, 240 - 24 * idx)
        base = np.full((512, 512, 3), lum, dtype="int16")
        noise = np.random.RandomState(idx).randint(-18, 19, size=(512, 512, 3))
        arr = np.clip(base + noise, 0, 255).astype("uint8")
        buf = io.BytesIO()
        Image.fromarray(arr).save(buf, format="PNG")
        return _b.b64encode(buf.getvalue()).decode()

    class Ctl(BaseHTTPRequestHandler):
        def log_message(self, *a):
            pass

        def _send(self, obj, code=200):
            body = _j.dumps(obj).encode("utf-8")
            self.send_response(code)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

        def do_GET(self):
            if self.path == "/info":
                return self._send({"app": "localdream", "protocol": 1,
                                   "version": "fake", "device": "FakePhone"})
            if self.path == "/status":
                return self._send({"serving_model_id": st["serving"],
                                   "state": st["state"], "message": None,
                                   "error_model_id": None,
                                   "width": st["width"], "height": st["height"]})
            return self._send({"error": "not found"}, 404)

        def do_POST(self):
            n = int(self.headers.get("Content-Length") or 0)
            try:
                body = _j.loads(self.rfile.read(n) or b"{}")
            except ValueError:
                body = {}
            if self.path == "/select":
                st["selects"] += 1
                st["serving"] = body.get("model_id")
                st["width"] = body.get("width")
                st["height"] = body.get("height")
                st["state"] = "running"
                return self._send({"ok": True})
            return self._send({"error": "not found"}, 404)

    class Gen(BaseHTTPRequestHandler):
        def log_message(self, *a):
            pass

        def do_GET(self):
            ok = self.path == "/health"
            body = b"{}"
            self.send_response(200 if ok else 404)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

        def do_POST(self):
            n = int(self.headers.get("Content-Length") or 0)
            try:
                st["payload"] = _j.loads(self.rfile.read(n) or b"{}")
            except ValueError:
                st["payload"] = {}
            img_in = st["payload"].get("image")
            if img_in:
                st["seen_images"] += 1
                # 记「这次送进来的图」与「上一次返回的图」的平均像素差：
                # 运镜接上了 → 送进来的是 warp 过的版本，差 > 0；
                # 运镜没接上（或 motion=none）→ 送进来的就是原图，差 ≈ 0。
                try:
                    arr = np.asarray(
                        Image.open(io.BytesIO(_b.b64decode(img_in))).convert("RGB"),
                        dtype=np.float32)
                    if st.get("last_out") is not None:
                        st["in_diffs"].append(
                            float(np.abs(arr - st["last_out"]).mean()))
                except Exception:
                    pass
            idx = st["calls"]
            st["calls"] += 1
            b64 = frame_png(idx)
            try:
                st["last_out"] = np.asarray(
                    Image.open(io.BytesIO(_b.b64decode(b64))).convert("RGB"),
                    dtype=np.float32)
            except Exception:
                pass
            self.send_response(200)
            self.send_header("Content-Type", "text/event-stream")
            self.end_headers()
            self.wfile.write(("event: complete\ndata: %s\n\n" % _j.dumps(
                {"type": "complete", "image": b64, "format": "png",
                 "seed": st["payload"].get("seed", 0)})).encode("utf-8"))

    ctl = HTTPServer(("127.0.0.1", 0), Ctl)
    gen = HTTPServer(("127.0.0.1", 0), Gen)
    for s in (ctl, gen):
        threading.Thread(target=s.serve_forever, daemon=True).start()
    ctl_port, gen_port = ctl.server_address[1], gen.server_address[1]

    keys = ("FLEET_LOCAL_DREAM", "FLEET_LOCAL_DREAM_CONTROL", "FLEET_LOCAL_DREAM_ENGINE",
            "FLEET_VIDEO_OUT", "FLEET_VIDEO_CLI", "FLEET_VIDEO_BACKEND",
            "FLEET_SD_BACKEND", "FLEET_SD_OUT", "FLEET_CAPABILITY_CACHE",
            "FLEET_FFMPEG", "HTTP_PROXY", "HTTPS_PROXY")
    saved = {k: os.environ.get(k) for k in keys}
    tmp = tempfile.mkdtemp(prefix="vg_selftest_")
    try:
        section("未配置时如实报错")
        for k in keys:
            os.environ.pop(k, None)
        # imageio-ffmpeg 装了的话 _ffmpeg() 一定能兜底出一个二进制，
        # 那测的就不是「未配置」而是「装了 ffmpeg」。这里按成空模拟干净机器。
        _real_ff = globals().get("_ffmpeg")
        globals()["_ffmpeg"] = lambda: ""
        try:
            r = run("a cat", backend=None)
        finally:
            globals()["_ffmpeg"] = _real_ff
        check(r["ok"] is False and ("未配置" in r["err"] or "pillow" in r["err"]),
              "没配后端 -> ok:false 且说未配置：%s" % r["err"][:70])
        check(r["path"] == "", "失败时 path 为空，不交假路径")

        section("空 prompt")
        r = run("   ")
        check(r["ok"] is False and "prompt" in r["err"], "空 prompt 被拦")

        section("分辨率白名单（表外尺寸手机会静默出噪声）")
        for wh in ("512x512", "768x1024", "1024x768"):
            w, h = _parse_wh(wh)
            check((w, h) in FRAME_SIZES, "%s 在白名单里" % wh)
        try:
            _parse_wh("600x600")
            check(False, "600x600 应该被拒")
        except RuntimeError as e:
            check("patch" in str(e), "600x600 被拒且说明没 patch")
        try:
            _parse_wh("512")
            check(False, "非 WxH 应该被拒")
        except RuntimeError:
            check(True, "非 WxH 格式被拒")

        section("backend 异常透出")
        def boom(*a, **kw):
            raise RuntimeError("后端炸了")
        r = run("x", backend=boom)
        check(r["ok"] is False and "后端炸了" in r["err"],
              "backend 异常 -> ok:false 带原因")

        section("帧链 /info -> /select -> /generate(SSE) -> mp4")
        os.environ["FLEET_LOCAL_DREAM"] = "127.0.0.1:%d" % gen_port
        os.environ["FLEET_LOCAL_DREAM_CONTROL"] = str(ctl_port)
        os.environ["FLEET_VIDEO_OUT"] = tmp
        # 代理指向死端口：局域网地址若被塞进代理，这条必然失败
        os.environ["HTTP_PROXY"] = "http://127.0.0.1:1"
        os.environ["HTTPS_PROXY"] = "http://127.0.0.1:1"

        st.update({"calls": 0, "seen_images": 0, "selects": 0, "state": "idle",
                   "serving": None, "width": None, "height": None,
                   "last_out": None, "in_diffs": []})
        mp4, fdir = localdream_backend(
            "a rainy street", duration=1, fps=4, size="512x512", seed=7,
            model="fake-model", out_dir=tmp, steps=4, stabilize=True, anchor=0.0,
            gen_fps=4, motion="push_in")
        check(os.path.isfile(mp4) and os.path.getsize(mp4) > 1024, "mp4 落盘且非空")
        frames = sorted(f for f in os.listdir(fdir) if f.startswith("f_"))
        check(len(frames) == 4, "播放帧数 = duration*fps = 4（实际 %d）" % len(frames))
        kfs = sorted(f for f in os.listdir(fdir) if f.startswith("kf_"))
        check(len(kfs) == 5,
              "关键帧数 = duration*gen_fps+1 = 5（实际 %d）" % len(kfs))
        with Image.open(os.path.join(fdir, frames[0])) as im:
            check(im.size == (512, 512), "帧尺寸 512x512（实际 %s）" % (im.size,))
        check(st["selects"] == 1, "/select 被调用一次（模型切换）")
        check(st["calls"] == 5,
              "只调了 5 次生成，不是 4 帧播放帧 —— 播放帧不花算力（实际 %d）"
              % st["calls"])
        check(st["seen_images"] == 4,
              "第 2 张关键帧起才带 image 走 img2img（实际 %d）" % st["seen_images"])
        p = st["payload"] or {}
        check(p.get("output_format") == "png", "显式要 png")
        check(isinstance(p.get("denoise_strength"), float), "img2img 带 denoise_strength")
        planf = os.path.join(fdir, "plan.json")
        check(os.path.isfile(planf), "落 plan.json 记账（关键帧/播放帧/运镜）")
        if os.path.isfile(planf):
            with open(planf, encoding="utf-8") as fh:
                pl = _j.load(fh)
            check(pl.get("keyframes") == 5 and pl.get("playframes") == 4,
                  "plan.json 记账对得上：kf=%s pf=%s"
                  % (pl.get("keyframes"), pl.get("playframes")))

        section("运镜到底接进 img2img 没有（这是这次改动的全部意义）")
        # 判据必须关掉稳定器再比 —— 稳定器会事后拉亮度/补锐度，
        # 那样「送进模型的输入」和「上次返回的原图」本来就不同，量不出运镜。
        # 关掉之后：none 的输入 == 上一关键帧原样（差 0），push_in 的输入 ==
        # 上一关键帧的 1.14 倍放大版（差必然 > 0）。
        def _probe(motion_name, sub):
            st.update({"calls": 0, "seen_images": 0, "selects": 0, "state": "idle",
                       "serving": None, "width": None, "height": None,
                       "last_out": None, "in_diffs": []})
            localdream_backend(
                "a rainy street", duration=1, fps=4, size="512x512", seed=7,
                model="fake-model", out_dir=os.path.join(tmp, sub), steps=4,
                stabilize=False, anchor=0.0, gen_fps=4, motion=motion_name)
            return list(st["in_diffs"])

        d_none = _probe("none", "probe_none")
        check(d_none and max(d_none) < 0.6,
              "none：输入就是上一关键帧原样（最大差 %.2f）" % (max(d_none) if d_none else -1))
        d_push = _probe("push_in", "probe_push")
        check(d_push and max(d_push) > 1.0,
              "push_in：关键帧输入被 warp 过（最大差 %.2f，共 %d 次）"
              % (max(d_push) if d_push else -1, len(d_push)))

        section("稳定器：假后端每帧变暗，开稳定器亮度要回来")
        def lum_of(path):
            with Image.open(path) as im:
                return sum(ImageStat.Stat(im.convert("RGB")).mean) / 3.0

        first = lum_of(os.path.join(fdir, frames[0]))
        last = lum_of(os.path.join(fdir, frames[-1]))
        check(abs(last - first) < 12,
              "开稳定器：末帧亮度贴住首帧（%.1f vs %.1f）" % (last, first))

        st.update({"calls": 0, "seen_images": 0, "selects": 0, "state": "idle",
                   "serving": None, "width": None, "height": None,
                   "last_out": None, "in_diffs": []})
        _mp4b, fdirb = localdream_backend(
            "a rainy street", duration=1, fps=4, size="512x512", seed=7,
            model="fake-model", out_dir=os.path.join(tmp, "raw"), steps=4,
            stabilize=False, anchor=0.0)
        framesb = sorted(f for f in os.listdir(fdirb) if f.startswith("f_"))
        firstb = lum_of(os.path.join(fdirb, framesb[0]))
        lastb = lum_of(os.path.join(fdirb, framesb[-1]))
        check(firstb - lastb > 30,
              "关稳定器：末帧明显更暗（%.1f -> %.1f），这就是帧链的真病"
              % (firstb, lastb))

        section("run() 默认后端")
        st.update({"calls": 0, "seen_images": 0, "selects": 0, "state": "idle",
                   "serving": None, "width": None, "height": None,
                   "last_out": None, "in_diffs": []})
        r = run("a rainy street", duration=1, fps=3, size="512x512", steps=4,
                model="fake-model")
        check(r["ok"] is True, "run() 成功：%s" % (r["err"] or "ok"))
        check(bool(r["path"]) and os.path.isfile(r["path"]),
              "run() 返回的 mp4 真实存在")

        section("直驱就绪 / 注入 DiffusionBackend / FLEET_VIDEO_BACKEND")
        os.environ.pop("FLEET_LOCAL_DREAM", None)
        os.environ["FLEET_LOCAL_DREAM_ENGINE"] = "127.0.0.1:8082"
        check(_localdream_ready() is True,
              "_localdream_ready() 认 FLEET_LOCAL_DREAM_ENGINE 直驱")
        try:
            import diffusion_backend as db
        except Exception as e:
            check(False, "diffusion_backend 可导入：%s" % e)
            db = None
        if db:
            class _FakeDB(db.DiffusionBackend):
                name = "fake_diffusion"
                calls = []
                def generate(self, prompt, neg="", size="512x512", steps=20, cfg=7.0,
                             seed=-1, model=None, image=None, denoise=None, on_progress=None):
                    self.calls.append((image, denoise))
                    return {"ok": True, "bytes": _b.b64decode(frame_png(len(self.calls))),
                            "backend": self.name, "ms": 1}
            fake = _FakeDB()
            mp4c, fdc = localdream_backend(
                "a rainy street", duration=1, fps=4, size="512x512", seed=7,
                out_dir=os.path.join(tmp, "inj"), steps=4, gen_fps=4,
                motion="push_in", backend=fake)
            check(os.path.isfile(mp4c) and len(fake.calls) == 5,
                  "注入 DiffusionBackend：mp4 落盘且关键帧仍是 5 次生成")
            check(fake.calls[0][0] is None and fake.calls[1][0] is not None
                  and fake.calls[1][1] > 0,
                  "注入后端收到 None→warp 图 + denoise 的 img2img 序列")
            r = run("a rainy street", duration=1, fps=4, steps=4,
                    backend=_FakeDB())
            check(r["ok"] is True and os.path.isfile(r["path"]),
                  "run(backend=DiffusionBackend) 自动适配")
            os.environ["FLEET_VIDEO_BACKEND"] = "litert_npu"
            def fake_sh(*args, **kw):
                if len(args) >= 3 and args[1] == "getprop":
                    return 0, {"ro.board.platform": "mt6991",
                               "ro.chipname": "MT6991"}.get(args[2], "") + "\n", ""
                if "pm" in args and "packages" in args:
                    return 0, "package:ai-edge-litert-sdk-mediatek\n", ""
                if "ls" in args:
                    return 0, "liblitert_runtime.so\n", ""
                if "which" in args:
                    return 1, "", ""
                return 0, "", ""
            def fake_runner(*a, **kw):
                return {"ok": True, "bytes": _b.b64decode(frame_png(0)),
                        "backend": "litert_npu"}
            real_probe = db.CapabilityProbe
            class _ProbeWithRunner(real_probe):
                def __init__(self, *a, **kw):
                    kw.setdefault("adb_sh", fake_sh)
                    if not kw.get("runners"):
                        kw["runners"] = {"litert_npu": fake_runner}
                    kw.setdefault("cache_path", os.path.join(tmp, "vg_video_cap.json"))
                    super().__init__(*a, **kw)
            db.CapabilityProbe = _ProbeWithRunner
            try:
                r2 = run("a rainy street", duration=1, fps=4, steps=4)
                check(r2["ok"] is True and os.path.isfile(r2["path"]),
                      "FLEET_VIDEO_BACKEND=litert_npu 走真三层探测并出片（%s）"
                      % (r2["err"] or "ok"))
                sel = db.backend_for(force=True)
                check(isinstance(sel, db.LiteRTNpuBackend)
                      and getattr(sel, "runner", None) is not None
                      and sel.generate("x")["ok"],
                      "探测晋级后端保留 runner 且 generate ok=True")
            finally:
                db.CapabilityProbe = real_probe
        _selftest_diffusion(tmp, frame_png, check, section)
    finally:
        for k, v in saved.items():
            if v is None:
                os.environ.pop(k, None)
            else:
                os.environ[k] = v
        for s in (ctl, gen):
            try:
                s.shutdown()
            except Exception:
                pass

    print("\n%s  %d passed, %d failed"
          % ("ALL PASS" if not tally["bad"] else "FAILED",
             tally["ok"], tally["bad"]))
    return 0 if not tally["bad"] else 1


if __name__ == "__main__":
    import sys
    if "--selftest" in sys.argv:
        raise SystemExit(_selftest())
    print("用法：python video_gen_runner.py --selftest")
