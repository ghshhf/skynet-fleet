package app.skynet.tianwang.next

import kotlin.math.cos
import kotlin.math.floor
import kotlin.math.max
import kotlin.math.min
import kotlin.math.round
import kotlin.math.roundToInt
import kotlin.math.sin
import kotlin.math.sqrt

/**
 * 端侧视频帧链的纯逻辑核心（无 Android 依赖，可直接 JVM 单测）。
 *
 * 架构与电脑侧 `video_gen_runner.py` + `fleet/motion.py` 一致：
 *   ① 关键帧（gen_fps，默认 6/秒）：模型只出稀疏关键帧，生成前先按运镜 warp 上一帧，
 *      再以低 denoise 做 img2img 补细节 —— 运动由几何精确决定，不靠模型自由发挥；
 *   ② 播放帧（play_fps，默认 24/秒）：不再调模型，把相邻关键帧都 warp 到同一时刻视角，
 *      用 smoothstep 交叉淡化合成，播放帧率因此是「免费」的。
 *
 * 所有相机量都是绝对时间求值，不累积误差，也没有任何随机性。
 */
object VideoLogic {

    enum class CameraMotion { PUSH_IN, PULL_OUT, PAN_LEFT, PAN_RIGHT, TILT_UP, TILT_DOWN, ORBIT }

    /**
     * 与电脑侧 `video_gen_runner.py::FRAME_SIZES` 逐项对齐。
     * 表外尺寸没有对应的 unet.bin patch，手机侧会静默回退 512 出彩色噪声，必须先挡住。
     */
    val SUPPORTED_SIZES: Set<Pair<Int, Int>> = setOf(
        512 to 512, 768 to 768, 1024 to 1024,
        768 to 512, 512 to 768, 1024 to 768, 768 to 1024,
    )

    /** 相机状态（绝对量）：画面中心、缩放、滚转弧度，与 fleet/motion.py::Camera 同义。 */
    data class CameraState(
        val cx: Float = 0.5f,
        val cy: Float = 0.5f,
        val scale: Float = 1f,
        val rotationRad: Float = 0f,
    )

    /** 一帧的时间线计划：序号、时间戳、归一化进度、绝对相机状态。 */
    data class FramePlan(
        val index: Int,
        val timeSec: Float,
        val progress: Float,
        val camera: CameraState,
        val isKeyframe: Boolean = true,
    )

    /** 运镜预设终点：(zoom, panX, panY, rotDeg, smoothEase)，对齐 fleet/motion.py::PRESETS。 */
    private data class Preset(
        val zoom: Float, val panX: Float, val panY: Float,
        val rotDeg: Float, val smooth: Boolean,
    )

    private val PRESETS: Map<CameraMotion, Preset> = mapOf(
        CameraMotion.PUSH_IN to Preset(1.14f, 0f, 0f, 0f, true),
        CameraMotion.PULL_OUT to Preset(0.88f, 0f, 0f, 0f, true),
        CameraMotion.PAN_LEFT to Preset(1.05f, -0.060f, 0f, 0f, false),
        CameraMotion.PAN_RIGHT to Preset(1.05f, 0.060f, 0f, 0f, false),
        CameraMotion.TILT_UP to Preset(1.06f, 0f, -0.045f, 0f, true),
        CameraMotion.TILT_DOWN to Preset(1.06f, 0f, 0.045f, 0f, true),
        CameraMotion.ORBIT to Preset(1.10f, 0.045f, 0f, -1.2f, true),
    )

    private val BASE_CAMERA = CameraState()

    fun isSupportedSize(w: Int, h: Int): Boolean = (w to h) in SUPPORTED_SIZES

    /** 表外尺寸直接抛错，绝不静默出噪声片。 */
    fun requireSupportedSize(w: Int, h: Int): Pair<Int, Int> {
        if (!isSupportedSize(w, h)) {
            val allowed = SUPPORTED_SIZES.sortedWith(compareBy({ it.first }, { it.second }))
                .joinToString("、") { "${it.first}x${it.second}" }
            throw IllegalArgumentException("视频帧链不支持 ${w}x${h}（无对应 patch，会出彩色噪声）。可选：$allowed")
        }
        return w to h
    }

    /** 平滑缓动 smoothstep：两端导数为 0，关键帧切换处速度不突变。 */
    fun blendWeight(t: Float): Float {
        val u = t.coerceIn(0f, 1f)
        return u * u * (3f - 2f * u)
    }

    /** 进度 u 处的绝对相机状态；与 fps 无关，只看归一化时间。 */
    fun cameraAt(motion: CameraMotion, progress: Float): CameraState {
        val p = PRESETS[motion] ?: throw IllegalArgumentException("未知运镜 $motion")
        val u = progress.coerceIn(0f, 1f)
        val e = if (p.smooth) blendWeight(u) else u
        return CameraState(
            cx = 0.5f + p.panX * e,
            cy = 0.5f + p.panY * e,
            scale = 1f + (p.zoom - 1f) * e,
            rotationRad = Math.toRadians(p.rotDeg.toDouble()).toFloat() * e,
        )
    }

    /**
     * 关键帧时间线：覆盖 [0, durationSec]，末尾正好落在 durationSec，
     * 否则最后一段时间没有「后一帧」可混，画面会突然停住。
     */
    fun keyframeTimeline(durationSec: Int, genFps: Int, motion: CameraMotion): List<FramePlan> {
        val dur = max(1, durationSec).toFloat()
        val fps = max(1, min(60, genFps)).toFloat()
        val n = max(2, round(dur * fps).toInt() + 1)
        return (0 until n).map { i ->
            val t = dur * i / (n - 1)
            val p = (t / dur).coerceIn(0f, 1f)
            FramePlan(i, t, p, cameraAt(motion, p), isKeyframe = true)
        }
    }

    /** 播放帧时间线：只做几何合成，不调模型。 */
    fun playbackTimeline(durationSec: Int, playFps: Int, motion: CameraMotion): List<FramePlan> {
        val dur = max(1, durationSec).toFloat()
        val fps = max(1, min(60, playFps)).toFloat()
        val n = max(2, round(dur * fps).toInt())
        return (0 until n).map { i ->
            val t = dur * i / n
            val p = (t / dur).coerceIn(0f, 1f)
            FramePlan(i, t, p, cameraAt(motion, p), isKeyframe = false)
        }
    }

    /** 按轨道最极端缩放算镜像外扩比例，避免 pull_out / pan 出黑边。 */
    fun padRatio(motion: CameraMotion, durationSec: Int): Float {
        val minScale = (0..16).minOf { cameraAt(motion, it / 16f).scale }
        if (minScale >= 0.999f) return 0f
        return min(0.45f, (1f / minScale - 1f) / 2f + 0.04f)
    }

    /**
     * 3×3 仿射矩阵（行优先），映射输出像素 → 输入像素：
     *   x_src = m[0]*x + m[1]*y + m[2]
     *   y_src = m[3]*x + m[4]*y + m[5]
     * 与 PIL Image.AFFINE 的 6 元组同义；无 pad 偏移时仅由 plan 与宽高决定。
     */
    fun motionMatrix(plan: FramePlan, width: Int, height: Int): FloatArray =
        affineBetween(FramePlan(-1, 0f, 0f, BASE_CAMERA), plan, width, height, 0f)

    /**
     * 从 camFrom 视角变到 camTo 视角的仿射；padRatio>0 时输入坐标含镜像外扩偏移。
     * 推导（世界坐标以参考画面为单位）：
     *   p = offset + ref/2 + ref·s0·Rot(-theta0)·(c1-c0) + (s0/s1)·Rot(theta1-theta0)·(o - center)
     */
    fun affineBetween(
        from: FramePlan,
        to: FramePlan,
        width: Int,
        height: Int,
        padRatio: Float = 0f,
    ): FloatArray {
        val w = max(1, width).toFloat()
        val h = max(1, height).toFloat()
        val c0 = from.camera
        val c1 = to.camera
        val k = c0.scale / c1.scale
        val dth = c1.rotationRad - c0.rotationRad
        val cosD = cos(dth).toFloat()
        val sinD = sin(dth).toFloat()
        val a = k * cosD
        val b = -k * sinD
        val d = k * sinD
        val e = k * cosD

        val dwx = c1.cx - c0.cx
        val dwy = c1.cy - c0.cy
        val c0cos = cos(-c0.rotationRad).toFloat()
        val c0sin = sin(-c0.rotationRad).toFloat()
        val qx = c0cos * dwx - c0sin * dwy
        val qy = c0sin * dwx + c0cos * dwy

        val ox = w * padRatio
        val oy = h * padRatio
        val inCx = ox + w * 0.5f + w * c0.scale * qx
        val inCy = oy + h * 0.5f + h * c0.scale * qy
        val cxO = w * 0.5f
        val cyO = h * 0.5f
        return floatArrayOf(
            a, b, inCx - (a * cxO + b * cyO),
            d, e, inCy - (d * cxO + e * cyO),
            0f, 0f, 1f,
        )
    }

    /** 找到 t 所在的关键帧区间，返回 (左帧下标, 交叉淡化进度 0..1)。 */
    fun segmentAt(plans: List<FramePlan>, timeSec: Float): Pair<Int, Float> {
        require(plans.isNotEmpty()) { "关键帧时间线为空" }
        if (plans.size == 1) return 0 to 0f
        val t = timeSec.coerceIn(plans.first().timeSec, plans.last().timeSec)
        for (i in 0 until plans.size - 1) {
            val t0 = plans[i].timeSec
            val t1 = plans[i + 1].timeSec
            if (t <= t1 || i == plans.size - 2) {
                val alpha = if (t1 <= t0) 0f else ((t - t0) / (t1 - t0)).coerceIn(0f, 1f)
                return i to alpha
            }
        }
        return plans.size - 2 to 0f
    }

    /** numpy 'reflect' 外扩后的源坐标：padRatio 对应的外扩像素在变换矩阵里已计入偏移。 */
    private fun mirrorSourceIndex(padded: Int, size: Int, pad: Int): Int {
        if (size <= 1) return 0
        val left = padded - pad
        val right = padded - pad - (size - 1)
        val src = when {
            left < 0 -> -left
            right > 0 -> size - 2 - right
            else -> left
        }
        return src.coerceIn(0, size - 1)
    }

    /** 按 3×3 仿射双线性采样裸 RGB，输出长度 outW*outH*3，越界按镜像外扩处理。 */
    fun frameRgb(
        srcRgb: ByteArray,
        srcW: Int, srcH: Int,
        matrix: FloatArray,
        outW: Int, outH: Int,
        padRatio: Float = 0f,
    ): ByteArray {
        require(matrix.size == 9) { "仿射矩阵必须是 3×3（9 个元素）" }
        require(srcW > 0 && srcH > 0 && outW > 0 && outH > 0) { "宽高必须为正" }
        require(srcRgb.size >= srcW * srcH * 3) { "源 RGB 字节数不足" }
        val px = round(srcW * padRatio).toInt()
        val py = round(srcH * padRatio).toInt()
        val out = ByteArray(outW * outH * 3)
        var o = 0
        for (y in 0 until outH) {
            val fy = y.toFloat()
            for (x in 0 until outW) {
                val fx = x.toFloat()
                val u = matrix[0] * fx + matrix[1] * fy + matrix[2]
                val vv = matrix[3] * fx + matrix[4] * fy + matrix[5]
                val x0 = floor(u).toInt()
                val y0 = floor(vv).toInt()
                val dx = u - x0
                val dy = vv - y0
                val sx0 = mirrorSourceIndex(x0, srcW, px)
                val sx1 = mirrorSourceIndex(x0 + 1, srcW, px)
                val sy0 = mirrorSourceIndex(y0, srcH, py)
                val sy1 = mirrorSourceIndex(y0 + 1, srcH, py)
                val w00 = (1f - dx) * (1f - dy)
                val w10 = dx * (1f - dy)
                val w01 = (1f - dx) * dy
                val w11 = dx * dy
                val i00 = (sy0 * srcW + sx0) * 3
                val i10 = (sy0 * srcW + sx1) * 3
                val i01 = (sy1 * srcW + sx0) * 3
                val i11 = (sy1 * srcW + sx1) * 3
                for (c in 0..2) {
                    // Byte 在 Kotlin 是有符号的，必须转无符号后再插值，否则 >=128 的像素会被夹成 0
                    val value = (srcRgb[i00 + c].toInt() and 0xFF) * w00 +
                        (srcRgb[i10 + c].toInt() and 0xFF) * w10 +
                        (srcRgb[i01 + c].toInt() and 0xFF) * w01 +
                        (srcRgb[i11 + c].toInt() and 0xFF) * w11
                    out[o++] = value.roundToInt().coerceIn(0, 255).toByte()
                }
            }
        }
        return out
    }

    /** 关键帧 img2img 前的几何 warp：上一关键帧从 cam0 推到 cam1。 */
    fun warpKeyframe(
        prevRgb: ByteArray,
        from: FramePlan,
        to: FramePlan,
        width: Int,
        height: Int,
        padRatio: Float,
    ): ByteArray = frameRgb(prevRgb, width, height,
        affineBetween(from, to, width, height, padRatio), width, height, padRatio)

    /** 线性交叉淡化：alpha=0 取 a，alpha=1 取 b（调用方通常先过 blendWeight）。 */
    fun blendRgb(a: ByteArray, b: ByteArray, alpha: Float): ByteArray {
        require(a.size == b.size) { "混合的两帧字节数不一致" }
        val t = alpha.coerceIn(0f, 1f)
        if (t <= 0f) return a.copyOf()
        if (t >= 1f) return b.copyOf()
        val out = ByteArray(a.size)
        var i = 0
        while (i < a.size) {
            out[i] = ((a[i].toInt() and 0xFF) * (1f - t) + (b[i].toInt() and 0xFF) * t)
                .roundToInt().coerceIn(0, 255).toByte()
            i++
        }
        return out
    }

    /**
     * 合成 t 时刻的播放帧：两相邻关键帧都 warp 到 camT 视角后 smoothstep 淡化，
     * 像素近似对齐，不会出现重影。
     */
    fun composePlaybackFrame(
        k0: ByteArray, k1: ByteArray,
        cam0: CameraState, cam1: CameraState, camT: CameraState,
        width: Int, height: Int,
        padRatio: Float,
        alpha: Float,
    ): ByteArray {
        val base = FramePlan(-1, 0f, 0f, BASE_CAMERA)
        val target = FramePlan(-1, 0f, 0f, camT)
        val a = frameRgb(k0, width, height,
            affineBetween(FramePlan(-1, 0f, 0f, cam0), target, width, height, padRatio),
            width, height, padRatio)
        val q = blendWeight(alpha)
        if (q <= 0f) return a
        val b = frameRgb(k1, width, height,
            affineBetween(FramePlan(-1, 0f, 0f, cam1), target, width, height, padRatio),
            width, height, padRatio)
        return blendRgb(a, b, q)
    }

    /** 复用 ImageDecodeLogic.appendRgbRow 的行打包约定，写 0xFFRRGGBB。 */
    fun appendRgbRow(argb: IntArray, out: ByteArray, offset: Int): Int =
        ImageDecodeLogic.appendRgbRow(argb, out, offset)

    /** 裸 RGB 转 ARGB 整型数组，供 Bitmap.setPixels / MediaCodec 前处理使用。 */
    fun rgbToArgb(rgb: ByteArray, w: Int, h: Int, out: IntArray = IntArray(w * h)): IntArray {
        require(rgb.size >= w * h * 3 && out.size >= w * h) { "RGB/ARGB 缓冲区不足" }
        var o = 0
        var p = 0
        for (i in 0 until w * h) {
            val r = rgb[o++].toInt() and 0xFF
            val g = rgb[o++].toInt() and 0xFF
            val b = rgb[o++].toInt() and 0xFF
            out[p++] = (0xFF shl 24) or (r shl 16) or (g shl 8) or b
        }
        return out
    }

    /** BT.601 limited range 亮度/色度（两个 2×2 色度块求均值后下采样）。 */
    private fun yuv(r: Int, g: Int, b: Int): IntArray {
        val y = 16 + ((66 * r + 129 * g + 25 * b + 128) shr 8)
        val u = 128 + ((-38 * r - 74 * g + 112 * b + 128) shr 8)
        val v = 128 + ((112 * r - 94 * g - 18 * b + 128) shr 8)
        return intArrayOf(y.coerceIn(0, 255), u.coerceIn(0, 255), v.coerceIn(0, 255))
    }

    /** RGB → NV12（Y 平面 + 交错 UV），供 MediaCodec COLOR_FormatYUV420SemiPlanar。 */
    fun rgbToNv12(rgb: ByteArray, w: Int, h: Int): ByteArray {
        require(w > 0 && h > 0 && w % 2 == 0 && h % 2 == 0) { "NV12 宽高必须为偶数" }
        require(rgb.size >= w * h * 3) { "RGB 字节数不足" }
        val ySize = w * h
        val out = ByteArray(ySize * 3 / 2)
        var p = 0
        for (y in 0 until h) {
            for (x in 0 until w) {
                val i = (y * w + x) * 3
                out[p++] = yuv(rgb[i].toInt() and 0xFF, rgb[i + 1].toInt() and 0xFF,
                    rgb[i + 2].toInt() and 0xFF)[0].toByte()
            }
        }
        var uv = ySize
        for (y in 0 until h step 2) {
            for (x in 0 until w step 2) {
                var uSum = 0; var vSum = 0
                for (dy in 0..1) {
                    for (dx in 0..1) {
                        val i = ((y + dy) * w + x + dx) * 3
                        val c = yuv(rgb[i].toInt() and 0xFF, rgb[i + 1].toInt() and 0xFF,
                            rgb[i + 2].toInt() and 0xFF)
                        uSum += c[1]; vSum += c[2]
                    }
                }
                out[uv++] = (uSum / 4).toByte()
                out[uv++] = (vSum / 4).toByte()
            }
        }
        return out
    }

    /** RGB → I420（Y/U/V 三平面），供 MediaCodec COLOR_FormatYUV420Planar。 */
    fun rgbToI420(rgb: ByteArray, w: Int, h: Int): ByteArray {
        require(w > 0 && h > 0 && w % 2 == 0 && h % 2 == 0) { "I420 宽高必须为偶数" }
        require(rgb.size >= w * h * 3) { "RGB 字节数不足" }
        val ySize = w * h
        val uvSize = ySize / 4
        val out = ByteArray(ySize + uvSize * 2)
        var p = 0
        for (y in 0 until h) {
            for (x in 0 until w) {
                val i = (y * w + x) * 3
                out[p++] = yuv(rgb[i].toInt() and 0xFF, rgb[i + 1].toInt() and 0xFF,
                    rgb[i + 2].toInt() and 0xFF)[0].toByte()
            }
        }
        var uOff = ySize
        var vOff = ySize + uvSize
        for (y in 0 until h step 2) {
            for (x in 0 until w step 2) {
                var uSum = 0; var vSum = 0
                for (dy in 0..1) {
                    for (dx in 0..1) {
                        val i = ((y + dy) * w + x + dx) * 3
                        val c = yuv(rgb[i].toInt() and 0xFF, rgb[i + 1].toInt() and 0xFF,
                            rgb[i + 2].toInt() and 0xFF)
                        uSum += c[1]; vSum += c[2]
                    }
                }
                out[uOff++] = (uSum / 4).toByte()
                out[vOff++] = (vSum / 4).toByte()
            }
        }
        return out
    }

    /** 稳定淡入淡出色差度量（PC 侧用它验证运动稳定性），仅供调试/测试。 */
    fun meanAbsDiff(a: ByteArray, b: ByteArray): Float {
        require(a.size == b.size && a.isNotEmpty()) { "帧字节数不一致" }
        var sum = 0L
        for (i in a.indices) sum += kotlin.math.abs(a[i].toInt() - b[i].toInt())
        return sum.toFloat() / a.size
    }

    /** 供外参校验：矩阵是否有限且 3×3。 */
    fun isFiniteMatrix(m: FloatArray): Boolean =
        m.size == 9 && m.all { it.isFinite() } && sqrt(m[0] * m[0] + m[4] * m[4]) > 0f
}
