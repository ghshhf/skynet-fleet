package app.skynet.tianwang.next

import android.content.ContentValues
import android.content.Context
import android.graphics.Bitmap
import android.media.MediaCodec
import android.media.MediaCodecInfo
import android.media.MediaFormat
import android.media.MediaMuxer
import android.net.Uri
import android.os.Environment
import android.os.ParcelFileDescriptor
import android.provider.MediaStore
import android.util.Base64
import kotlinx.coroutines.Dispatchers
import kotlinx.coroutines.withContext
import java.io.ByteArrayOutputStream
import java.io.File
import java.util.concurrent.atomic.AtomicBoolean
import kotlin.math.max
import kotlin.math.min
import kotlin.math.round

private const val DEFAULT_VIDEO_NEGATIVE =
    "lowres, bad anatomy, worst face, extra fingers, missing fingers, blurry, watermark, text, signature"

/**
 * 端侧视频生成编排层：复用 ImageEngine 的 QNN 扩散引擎逐张出稀疏关键帧，
 * 由 VideoLogic 做几何运镜与交叉淡化合成播放帧，再用 MediaCodec + MediaMuxer 编 H.264 mp4。
 *
 * 无新增 native 模型，也不产出黑底占位片：没有可用后端 / 模型 / patch 时直接返回
 * 带 UNAVAILABLE 原因的失败。整段帧链在 ImageEngine.diffusionGate 内串行执行，
 * 与「本机出图」共用同一 HTP 独占闸门，不并发拉扩散进程。
 */
object VideoEngine {

    data class VideoRequest(
        val prompt: String,
        val negative: String = DEFAULT_VIDEO_NEGATIVE,
        val durationSec: Int = 3,
        val playFps: Int = 24,
        val genFps: Int = 6,
        val size: Pair<Int, Int> = 512 to 512,
        val motion: VideoLogic.CameraMotion = VideoLogic.CameraMotion.PUSH_IN,
        val steps: Int = 12,
        val cfg: Float = 7f,
        val seed: Long = -1,
        val denoise: Float = 0.28f,
        val model: String? = null,
        val style: String? = null,
    )

    data class VideoProgress(
        val stage: String,
        val current: Int,
        val total: Int,
        val message: String,
    )

    data class VideoResult(
        val path: String,
        val keyframes: Int,
        val frames: Int,
        val durationSec: Int,
        val backend: DiffusionBackendKind,
    )

    private val running = AtomicBoolean(false)
    private val canceled = AtomicBoolean(false)
    @Volatile private var errorText = ""

    fun isGenerating(): Boolean = running.get()
    val lastError: String get() = errorText
    fun cancel() { canceled.set(true) }

    suspend fun generate(
        ctx: Context,
        req: VideoRequest,
        onProgress: (VideoProgress) -> Unit = {},
    ): Result<VideoResult> = withContext(Dispatchers.IO) {
        if (!running.compareAndSet(false, true)) {
            return@withContext Result.failure(IllegalStateException("已有视频生成任务在进行"))
        }
        canceled.set(false)
        errorText = ""
        try {
            generateInner(ctx, req, onProgress)
        } catch (t: Throwable) {
            errorText = t.message ?: t.toString()
            Result.failure(t)
        } finally {
            running.set(false)
        }
    }

    private fun unavailable(reason: String): Result<Nothing> {
        val msg = "UNAVAILABLE：$reason（不生成黑底占位片）"
        errorText = msg
        return Result.failure(IllegalStateException(msg))
    }

    private suspend fun generateInner(
        ctx: Context,
        req: VideoRequest,
        onProgress: (VideoProgress) -> Unit,
    ): Result<VideoResult> {
        // 1) 后端探测：先判可用性，不静默降级
        val probe = VideoBackendProbe.probe(ctx)
        val best = probe.preferred
        if (best == null || !best.ready) {
            val reason = probe.candidates.firstOrNull { it.kind == DiffusionBackendKind.UNAVAILABLE }?.reason
                ?: "本机没有可用的扩散后端"
            return unavailable(reason)
        }
        if (best.kind != DiffusionBackendKind.QNN_HTP) {
            return unavailable("探测到 ${best.label}，但端侧视频帧链目前只接入 QNN HTP 引擎（${best.reason}）")
        }

        // 2) 固定形状闸 + 模型与 patch 校验（表外尺寸无 patch 会出彩色噪声）
        val (w, h) = runCatching {
            VideoLogic.requireSupportedSize(req.size.first, req.size.second)
        }.getOrElse { return unavailable(it.message ?: "不支持的帧尺寸") }
        val models = ImageEngine.scan(ctx)
        val model = (req.model?.let { name -> models.firstOrNull { it.name == name } }
            ?: models.firstOrNull())
            ?: return unavailable("本机没有扩散模型权重（${ImageEngine.root(ctx)}/models），请先下载")
        if (ImageEngineLogic.patchFor(model.dir, w, h) == null && !(w == 512 && h == 512)) {
            return unavailable("模型 ${model.name} 缺少 ${w}x${h}.patch，不能生成该尺寸视频")
        }
        if (!ImageEngine.hasRuntime(ctx)) {
            return unavailable("QNN HTP 运行库未安装（libQnnHtpV69.so）")
        }

        // 3) 持共享闸门跑完整帧链：期间 ImageEngine.ensureStarted/generate 排队，不杀进程
        return ImageEngine.withDiffusionGate {
            if (canceled.get()) return@withDiffusionGate unavailable("用户已取消")
            val started = ImageEngine.ensureStartedUnlocked(ctx, model.name, w, h)
            if (started.isFailure) {
                return@withDiffusionGate Result.failure(
                    started.exceptionOrNull() ?: IllegalStateException("扩散引擎启动失败"))
            }

            val timeline = VideoLogic.keyframeTimeline(req.durationSec, req.genFps, req.motion)
            val pad = VideoLogic.padRatio(req.motion, req.durationSec)
            val baseSeed = if (req.seed >= 0) req.seed else System.currentTimeMillis() % 1_000_000L
            val keyframes = ArrayList<ByteArray>(timeline.size)
            var prevRgb: ByteArray? = null
            var prevPlan: VideoLogic.FramePlan? = null

            for (i in timeline.indices) {
                if (canceled.get()) return@withDiffusionGate unavailable("用户已取消")
                val plan = timeline[i]
                val useSteps = if (i == 0) req.steps else max(6, round(req.steps * 0.65).toInt())
                var imageB64: String? = null
                var denoise: Double? = null
                val prev = prevRgb
                val pPlan = prevPlan
                if (i > 0 && prev != null && pPlan != null) {
                    // 先按运镜把上一关键帧 warp 到当前视角，再用低 denoise 补细节
                    val warped = VideoLogic.warpKeyframe(prev, pPlan, plan, w, h, pad)
                    val png = pngBytes(w, h, VideoLogic.rgbToArgb(warped, w, h))
                    imageB64 = Base64.encodeToString(png, Base64.NO_WRAP)
                    denoise = req.denoise.coerceIn(0f, 1f).toDouble()
                }
                onProgress(VideoProgress(
                    "关键帧", i + 1, timeline.size,
                    "关键帧 ${i + 1}/${timeline.size} · t=${"%.2f".format(plan.timeSec)}s"))
                val gen = ImageEngine.generateUnlocked(
                    ctx = ctx,
                    prompt = req.prompt,
                    negative = req.negative,
                    w = w, h = h,
                    steps = useSteps,
                    cfg = req.cfg,
                    seed = baseSeed + i,
                    style = req.style,
                    onProgress = { onProgress(VideoProgress("关键帧", i + 1, timeline.size, it)) },
                    image = imageB64,
                    denoiseStrength = denoise,
                )
                if (gen.isFailure) {
                    return@withDiffusionGate Result.failure(
                        gen.exceptionOrNull() ?: IllegalStateException("关键帧 $i 生成失败"))
                }
                val rgb = decodeRgb(gen.getOrThrow(), w, h)
                    ?: return@withDiffusionGate unavailable("关键帧 $i 解码失败或尺寸不是 ${w}x${h}")
                keyframes.add(rgb)
                prevRgb = rgb
                prevPlan = plan
            }
            if (keyframes.size < 2) {
                return@withDiffusionGate unavailable("只出了 ${keyframes.size} 张关键帧，凑不成视频")
            }

            // 4) 播放帧不调模型，纯 warp + 交叉淡化，直接进 H.264 编码器
            val plays = VideoLogic.playbackTimeline(req.durationSec, req.playFps, req.motion)
            val name = "tianwang_video_${System.currentTimeMillis()}.mp4"
            val bound = openEncoder(w, h, req.playFps)
                ?: return@withDiffusionGate unavailable("本机 MediaCodec 不支持 H.264 编码（AVC）")
            val encoder = bound.codec
            val session = runCatching { openMuxer(ctx, name, bound.semiPlanar) }.getOrElse {
                runCatching { encoder.release() }
                return@withDiffusionGate unavailable("打不开视频输出：${it.message}")
            }
            val info = MediaCodec.BufferInfo()
            var ok = false
            try {
                for (i in plays.indices) {
                    if (canceled.get()) throw InterruptedException("用户已取消")
                    session.drain(encoder, info, 20_000L)
                    val inIdx = encoder.dequeueInputBuffer(100_000L)
                    if (inIdx >= 0) {
                        val buf = encoder.getInputBuffer(inIdx) ?: error("编码器输入缓冲为空")
                        buf.clear()
                        val frame = playbackFrame(plays[i], timeline, keyframes, w, h, pad, session.semiPlanar)
                        buf.put(frame)
                        val pts = i * 1_000_000L / req.playFps
                        encoder.queueInputBuffer(inIdx, 0, buf.position(), pts, 0)
                        onProgress(VideoProgress("合成编码", i + 1, plays.size,
                            "合成播放帧 ${i + 1}/${plays.size}"))
                    }
                }
                // ByteBuffer 输入编码器不能用 signalEndOfInputStream()（那只适用于 createInputSurface 的 Surface 输入）；
                // 必须排一个空输入缓冲并带 BUFFER_FLAG_END_OF_STREAM 结束码流。
                val eosDeadline = System.currentTimeMillis() + 10_000
                var eosQueued = false
                while (!eosQueued && System.currentTimeMillis() < eosDeadline) {
                    val eosIdx = encoder.dequeueInputBuffer(100_000L)
                    if (eosIdx >= 0) {
                        encoder.queueInputBuffer(eosIdx, 0, 0, 0L, MediaCodec.BUFFER_FLAG_END_OF_STREAM)
                        eosQueued = true
                    }
                }
                if (!eosQueued) error("编码器输入缓冲超时，无法写入结束标记")
                val deadline = System.currentTimeMillis() + 30_000
                while (!session.drain(encoder, info, 100_000L) &&
                    System.currentTimeMillis() < deadline) { /* 排空编码器 */ }
                if (!session.muxerStarted) error("视频编码器没有产出轨道")
                ok = true
            } finally {
                runCatching { encoder.stop() }
                runCatching { encoder.release() }
                session.close(ctx, ok)
            }
            Result.success(VideoResult(
                path = session.path,
                keyframes = keyframes.size,
                frames = plays.size,
                durationSec = req.durationSec,
                backend = DiffusionBackendKind.QNN_HTP,
            ))
        }
    }

    private fun playbackFrame(
        plan: VideoLogic.FramePlan,
        timeline: List<VideoLogic.FramePlan>,
        keyframes: List<ByteArray>,
        w: Int, h: Int,
        pad: Float,
        semiPlanar: Boolean,
    ): ByteArray {
        val (i, alpha) = VideoLogic.segmentAt(timeline, plan.timeSec)
        val j = min(i + 1, keyframes.lastIndex)
        val rgb = VideoLogic.composePlaybackFrame(
            keyframes[i], keyframes[j],
            timeline[i].camera, timeline[j].camera, plan.camera,
            w, h, pad, alpha)
        return if (semiPlanar) VideoLogic.rgbToNv12(rgb, w, h) else VideoLogic.rgbToI420(rgb, w, h)
    }

    private fun pngBytes(w: Int, h: Int, argb: IntArray): ByteArray {
        val bmp = Bitmap.createBitmap(argb, w, h, Bitmap.Config.ARGB_8888)
        return try {
            val bos = ByteArrayOutputStream()
            if (!bmp.compress(Bitmap.CompressFormat.PNG, 100, bos)) error("关键帧 PNG 编码失败")
            bos.toByteArray()
        } finally {
            bmp.recycle()
        }
    }

    /** 解码引擎回的 PNG 并按 ImageDecodeLogic.appendRgbRow 约定打包裸 RGB；尺寸不符直接拒绝。 */
    private fun decodeRgb(bytes: ByteArray, w: Int, h: Int): ByteArray? = runCatching {
        val bmp = ImageEngine.decodeBitmap(bytes, applyExif = false) ?: return null
        try {
            if (bmp.width != w || bmp.height != h) return null
            val rgb = ByteArray(w * h * 3)
            val row = IntArray(w)
            var off = 0
            for (y in 0 until h) {
                bmp.getPixels(row, 0, w, 0, y, w, 1)
                off = VideoLogic.appendRgbRow(row, rgb, off)
            }
            rgb
        } finally {
            bmp.recycle()
        }
    }.getOrNull()

    /** NV12 优先，个别编码器只认 I420 时退回三平面，避免整段生成白跑。 */
    private fun openEncoder(w: Int, h: Int, fps: Int): BoundCodec? {
        val formats = listOf(
            MediaCodecInfo.CodecCapabilities.COLOR_FormatYUV420SemiPlanar to true,
            MediaCodecInfo.CodecCapabilities.COLOR_FormatYUV420Planar to false,
        )
        for ((colorFormat, semiPlanar) in formats) {
            val codec = runCatching { MediaCodec.createEncoderByType(MediaFormat.MIMETYPE_VIDEO_AVC) }
                .getOrNull() ?: continue
            val format = MediaFormat.createVideoFormat(MediaFormat.MIMETYPE_VIDEO_AVC, w, h).apply {
                setInteger(MediaFormat.KEY_COLOR_FORMAT, colorFormat)
                setInteger(MediaFormat.KEY_BIT_RATE, (w * h * fps * 0.18).toInt().coerceAtLeast(1_000_000))
                setInteger(MediaFormat.KEY_FRAME_RATE, fps)
                setInteger(MediaFormat.KEY_I_FRAME_INTERVAL, 2)
            }
            val ok = runCatching {
                codec.configure(format, null, null, MediaCodec.CONFIGURE_FLAG_ENCODE)
                codec.start()
                true
            }.getOrDefault(false)
            if (ok) return codec.withFormat(semiPlanar)
            runCatching { codec.release() }
        }
        return null
    }

    /** 与 openEncoder 选择的像素格式绑定，避免输出平面排布错配。 */
    private class BoundCodec(val codec: MediaCodec, val semiPlanar: Boolean)
    private fun MediaCodec.withFormat(semiPlanar: Boolean) = BoundCodec(this, semiPlanar)

    private class MuxSession(
        val muxer: MediaMuxer,
        val path: String,
        val uri: Uri?,
        val pfd: ParcelFileDescriptor?,
        val file: File?,
        val semiPlanar: Boolean,
    ) {
        var trackIndex = -1
        var muxerStarted = false

        fun drain(encoder: MediaCodec, info: MediaCodec.BufferInfo, timeoutUs: Long): Boolean {
            var eos = false
            while (true) {
                when (val idx = encoder.dequeueOutputBuffer(info, timeoutUs)) {
                    MediaCodec.INFO_TRY_AGAIN_LATER -> return eos
                    MediaCodec.INFO_OUTPUT_FORMAT_CHANGED -> {
                        trackIndex = muxer.addTrack(encoder.outputFormat)
                        muxer.start()
                        muxerStarted = true
                    }
                    MediaCodec.INFO_OUTPUT_BUFFERS_CHANGED -> Unit
                    else -> {
                        if (idx >= 0) {
                            if (info.size > 0 && muxerStarted) {
                                encoder.getOutputBuffer(idx)?.let { buf ->
                                    buf.position(info.offset)
                                    buf.limit(info.offset + info.size)
                                    muxer.writeSampleData(trackIndex, buf, info)
                                }
                            }
                            encoder.releaseOutputBuffer(idx, false)
                            if (info.flags and MediaCodec.BUFFER_FLAG_END_OF_STREAM != 0) eos = true
                        }
                    }
                }
            }
        }

        fun close(ctx: Context, ok: Boolean) {
            runCatching { if (muxerStarted) muxer.stop() }
            runCatching { muxer.release() }
            runCatching { pfd?.close() }
            if (!ok) {
                val u = uri
                val f = file
                if (u != null) runCatching { ctx.contentResolver.delete(u, null, null) }
                if (f != null) runCatching { f.delete() }
            }
        }
    }

    /** 保存到 MediaStore.Video（Movies/Tianwang），打不开时退回 App 私有 Movies 目录。 */
    private fun openMuxer(ctx: Context, name: String, semiPlanar: Boolean): MuxSession {
        val values = ContentValues().apply {
            put(MediaStore.Video.Media.DISPLAY_NAME, name)
            put(MediaStore.Video.Media.MIME_TYPE, "video/mp4")
            put(MediaStore.Video.Media.RELATIVE_PATH,
                Environment.DIRECTORY_MOVIES + "/Tianwang")
        }
        val uri = runCatching {
            ctx.contentResolver.insert(MediaStore.Video.Media.EXTERNAL_CONTENT_URI, values)
        }.getOrNull()
        val pfd = uri?.let { runCatching { ctx.contentResolver.openFileDescriptor(it, "rw") }.getOrNull() }
        if (pfd != null) {
            return MuxSession(
                MediaMuxer(pfd.fileDescriptor, MediaMuxer.OutputFormat.MUXER_OUTPUT_MPEG_4),
                "相册/Movies/Tianwang/$name", uri, pfd, null, semiPlanar)
        }
        val dir = File(ctx.getExternalFilesDir(Environment.DIRECTORY_MOVIES), "Tianwang")
        dir.mkdirs()
        val file = File(dir, name)
        return MuxSession(
            MediaMuxer(file.absolutePath, MediaMuxer.OutputFormat.MUXER_OUTPUT_MPEG_4),
            file.absolutePath, null, null, file, semiPlanar)
    }
}
