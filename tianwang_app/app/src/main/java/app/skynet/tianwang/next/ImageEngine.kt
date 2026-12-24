package app.skynet.tianwang.next

import android.content.ContentValues
import android.content.Context
import android.graphics.Bitmap
import android.graphics.BitmapFactory
import android.graphics.Matrix
import android.os.Environment
import android.provider.MediaStore
import android.util.Base64
import androidx.compose.ui.graphics.ImageBitmap
import androidx.compose.ui.graphics.asImageBitmap
import kotlinx.coroutines.Dispatchers
import kotlinx.coroutines.sync.Mutex
import kotlinx.coroutines.sync.withLock
import kotlinx.coroutines.withContext
import okhttp3.MediaType.Companion.toMediaType
import okhttp3.OkHttpClient
import okhttp3.Request
import okhttp3.RequestBody.Companion.toRequestBody
import org.json.JSONObject
import java.io.File
import java.security.MessageDigest
import java.util.concurrent.TimeUnit
import kotlin.math.min

/**
 * 本机出图：手机自己 exec 自带的 diffusion 引擎，自己发请求、自己存图。
 *
 * 引擎二进制是随 APK 走的 `libstable_diffusion_core.so`（jniLibs），
 * 模型/QNN 库是本机数据（外部私有目录 ld/）。全程没有第二个 App 需要先装好、
 * 先打开、先开 host mode —— 能力就在这台手机、这个 App 里。
 *
 * 直驱协议取自电脑上跑通过的 `fleet/engine.py` + `image_gen_runner.py`：
 *   POST /generate (SSE) → event: complete → data: {"type":"complete","image":"<png base64>"}
 * 分辨率不是请求参数而是启动参数，非 512x512 必须带对应 patch，否则出彩色噪声。
 */
object ImageEngine {

    const val DEFAULT_PORT = 8083
    /** 放大服务独立端口，与生成口并存（真机实测 --upscaler_mode 不占 QNN/HTP 独占）。 */
    const val DEFAULT_UPSCALE_PORT = 8084
    private const val PREF = "tianwang_image"

    /**
     * 一台手机上同一时刻只能有一个 diffusion 进程（HTP 独占）。
     * 这个闸门由图像与视频引擎共用：VideoEngine 持锁跑完整帧链，
     * 期间任何 ImageEngine.ensureStarted/generate 都会排队，绝不并发拉进程或打断生成。
     */
    internal val diffusionGate = Mutex()

    @Volatile private var process: Process? = null
    @Volatile private var started: StartKey? = null
    private val logLines = ArrayDeque<String>()
    @Volatile private var lastErr = ""

    /** 放大服务是独立进程（--upscaler_mode），与生成引擎分开管理，互不误杀。 */
    @Volatile private var upProcess: Process? = null
    private val upLogLines = ArrayDeque<String>()

    private val client = OkHttpClient.Builder()
        .connectTimeout(5, TimeUnit.SECONDS)
        .readTimeout(300, TimeUnit.SECONDS)
        .writeTimeout(30, TimeUnit.SECONDS)
        .retryOnConnectionFailure(false)
        .build()

    private data class StartKey(val model: String, val w: Int, val h: Int, val type: String, val port: Int)

    data class ImageModel(val name: String, val dir: File, val sizes: List<Pair<Int, Int>>)

    // ---------- 配置：路径是可改的数据，不是焊死在代码里的常量 ----------

    private fun sp(ctx: Context) = ctx.getSharedPreferences(PREF, Context.MODE_PRIVATE)

    fun root(ctx: Context): File {
        val saved = sp(ctx).getString("root", "") ?: ""
        return if (saved.isNotBlank()) File(saved)
        else File(ctx.getExternalFilesDir(null), "ld")
    }

    fun setRoot(ctx: Context, path: String) {
        sp(ctx).edit().putString("root", path.trim()).apply()
        stop()
    }

    fun port(ctx: Context): Int = sp(ctx).getInt("port", DEFAULT_PORT)

    fun setPort(ctx: Context, p: Int) {
        sp(ctx).edit().putInt("port", p.coerceIn(1024, 65535)).apply()
        stop()
    }

    fun type(ctx: Context): String = sp(ctx).getString("type", "sd15npu") ?: "sd15npu"

    fun setType(ctx: Context, t: String) {
        val v = t.trim().lowercase()
        if (!ImageEngineLogic.isKnownType(v)) return
        sp(ctx).edit().putString("type", v).apply()
        stop()
    }

    // ---------- 扫描本机模型 ----------

    /**
     * 只认真带权重的目录；upscaler_* 不是底模，不混进来。
     * SD 系认 unet.bin；DiT 系权重文件名不同，认目录里任意 *.bin（交给引擎判定）。
     */
    fun scan(ctx: Context): List<ImageModel> = runCatching {
        val md = File(root(ctx), "models")
        if (!md.isDirectory) return emptyList()
        md.listFiles { f -> f.isDirectory && ImageEngineLogic.isModelDir(f) }
            ?.sortedBy { it.name }
            ?.map { d ->
                val sizes = mutableListOf(512 to 512)
                d.listFiles { f -> f.isFile && f.name.endsWith(".patch") }?.forEach { f ->
                    ImageEngineLogic.parsePatchName(f.name.removeSuffix(".patch"))?.let { sizes.add(it) }
                }
                ImageModel(d.name, d, sizes.distinct().sortedWith(compareBy({ it.first }, { it.second })))
            } ?: emptyList()
    }.getOrDefault(emptyList())

    /** QNN 库优先用 APK 解包出来的（能 dlopen）；用户自定义目录里那份也能兜底。 */
    fun qnnDir(ctx: Context): String {
        val lib = ctx.applicationInfo.nativeLibraryDir
        return if (File(lib, "libQnnHtpV69.so").isFile) lib
        else File(root(ctx), "runtime_libs").absolutePath
    }

    fun hasRuntime(ctx: Context): Boolean =
        File(qnnDir(ctx), "libQnnHtpV69.so").isFile

    // ---------- 引擎进程 ----------

    fun status(ctx: Context): String {
        val key = started
        val alive = process?.isAlive == true
        return when {
            key == null -> "引擎未启动"
            !alive -> "引擎已退出${if (lastErr.isBlank()) "" else " · $lastErr"}"
            else -> "${key.model} · ${key.w}×${key.h} · ${key.type} · :${key.port}"
        }
    }

    fun lastLog(): String = synchronized(logLines) { logLines.takeLast(12).joinToString("\n") }

    private fun note(line: String) {
        synchronized(logLines) {
            logLines.addLast(line.take(300))
            while (logLines.size > 100) logLines.removeFirst()
        }
        if (line.contains("error", true) || line.contains("failed", true) ||
            line.contains("denied", true) || line.contains("0x3", true)) {
            lastErr = line.take(200)
        }
    }

    fun stop() {
        runCatching { process?.destroyForcibly() }
        process = null
        started = null
    }

    /** 与 VideoEngine 共用的串行闸门；持锁期间不会并发启动第二个 HTP 进程。 */
    internal suspend fun <T> withDiffusionGate(block: suspend () -> T): T =
        diffusionGate.withLock { block() }

    /** 参数没变且活着就复用；变了先 kill 再拉（HTP 独占，kill 后留 1.5s）。 */
    suspend fun ensureStarted(
        ctx: Context, model: String, w: Int, h: Int,
    ): Result<String> = withDiffusionGate { ensureStartedUnlocked(ctx, model, w, h) }

    /** 闸门内调用版本（VideoEngine 持锁编排整段帧链时用，避免重入死锁）。 */
    internal suspend fun ensureStartedUnlocked(
        ctx: Context, model: String, w: Int, h: Int,
    ): Result<String> = withContext(Dispatchers.IO) {
        val p = port(ctx)
        val t = type(ctx)
        val cur = started
        if (cur != null && cur.model == model && cur.w == w && cur.h == h &&
            cur.type == t && cur.port == p && process?.isAlive == true && health(p)) {
            return@withContext Result.success("引擎已就绪（复用）")
        }
        stop()
        Thread.sleep(1500)

        val rt = root(ctx)
        val modelDir = File(rt, "models/$model")
        if (!ImageEngineLogic.isModelDir(modelDir)) {
            return@withContext Result.failure(IllegalStateException(
                "模型目录里没有权重（SD 要 unet.bin / DiT 要 *.bin）：${modelDir.absolutePath}"))
        }
        val lib = ctx.applicationInfo.nativeLibraryDir
        // QNN 库随 APK 解包到 nativeLibraryDir（/sdcard 是 noexec，dlopen 会失败）；
        // 用户改了资源目录、自己放了另一套 QNN 时，退回那份。
        val qnn = qnnDir(ctx)
        // DiT 系（zimage/klein/qwen21/krea2turbo）是另一个二进制 libdit_engine.so；
        // 与服务端 fleet/engine.py::exec_for 同一规则，别在这里分叉。
        val exe = File(lib, ImageEngineLogic.execFor(t))
        if (!exe.isFile) {
            return@withContext Result.failure(IllegalStateException("APK 里没有出图引擎 ${exe.name}（type=$t）"))
        }

        val cmd = mutableListOf(
            exe.absolutePath, "--type", t,
            "--model_dir", modelDir.absolutePath,
            "--lib_dir", qnn,
            "--port", p.toString(),
        )
        ImageEngineLogic.patchFor(modelDir, w, h)?.let { cmd += listOf("--patch", it.absolutePath) }

        lastErr = ""
        synchronized(logLines) { logLines.clear() }
        val proc = runCatching {
            val pb = ProcessBuilder(cmd)
            pb.environment()["LD_LIBRARY_PATH"] =
                listOf(lib, qnn, "/vendor/lib64", "/system/lib64").joinToString(":")
            pb.environment()["ADSP_LIBRARY_PATH"] =
                "$qnn;/vendor/dsp/cdsp;/vendor/lib/rfsa/adsp;/system/lib/rfsa/adsp;"
            pb.environment()["DSP_LIBRARY_PATH"] = "$qnn;/vendor/dsp/cdsp"
            pb.redirectErrorStream(true)
            pb.start()
        }.getOrElse {
            return@withContext Result.failure(IllegalStateException("拉不起引擎：${it.message}"))
        }
        process = proc
        started = StartKey(model, w, h, t, p)
        // 引擎日志会一直往 stdout 写；不读会把管道塞满、进程卡死。
        Thread {
            runCatching {
                proc.inputStream.bufferedReader().use { r ->
                    while (true) note(r.readLine() ?: break)
                }
            }
        }.apply { isDaemon = true; name = "tw-img-engine-log" }.start()

        // 冷启动要加载约 1.2G 权重，实测 22~25s；给到 90s。
        val deadline = System.currentTimeMillis() + 90_000
        while (System.currentTimeMillis() < deadline) {
            if (!proc.isAlive) {
                return@withContext Result.failure(
                    IllegalStateException("引擎进程退出了 · ${lastErr.ifBlank { lastLog().takeLast(200) }}"))
            }
            if (health(p)) return@withContext Result.success("引擎就绪 · ${w}×${h}")
            Thread.sleep(1000)
        }
        Result.failure(IllegalStateException("引擎 90s 内没就绪 · ${lastErr.ifBlank { lastLog().takeLast(200) }}"))
    }

    private fun health(p: Int): Boolean = runCatching {
        client.newCall(Request.Builder().url("http://127.0.0.1:$p/health").get().build())
            .execute().use { it.isSuccessful }
    }.getOrDefault(false)

    // ---------- 出图 ----------

    suspend fun generate(
        ctx: Context,
        prompt: String,
        negative: String,
        w: Int, h: Int,
        steps: Int,
        cfg: Float,
        seed: Long,
        style: String? = null,
        image: String? = null,
        denoiseStrength: Double? = null,
        // onProgress 必须留在末尾：ImageScreen 用尾随 lambda 传进度回调
        onProgress: (String) -> Unit = {},
    ): Result<ByteArray> = withDiffusionGate {
        generateUnlocked(ctx, prompt, negative, w, h, steps, cfg, seed,
            style, image, denoiseStrength, onProgress)
    }

    /** 闸门内调用版本；image/denoiseStrength 仅在 img2img 时非空，文生图路径零变化。 */
    internal suspend fun generateUnlocked(
        ctx: Context,
        prompt: String,
        negative: String,
        w: Int, h: Int,
        steps: Int,
        cfg: Float,
        seed: Long,
        style: String? = null,
        image: String? = null,
        denoiseStrength: Double? = null,
        onProgress: (String) -> Unit = {},
    ): Result<ByteArray> = withContext(Dispatchers.IO) {
        val (p, n) = ImageEngineLogic.applyStyle(prompt, negative, style)
        val body = ImageEngineLogic.payload(p, n, w, h, steps, cfg, seed, image, denoiseStrength)
        val req = Request.Builder()
            .url("http://127.0.0.1:${port(ctx)}/generate")
            .post(body.toRequestBody("application/json".toMediaType()))
            .header("Accept", "text/event-stream")
            .build()
        runCatching {
            client.newCall(req).execute().use { resp ->
                if (!resp.isSuccessful) {
                    error("引擎 HTTP ${resp.code} · ${resp.body?.string()?.take(200).orEmpty()}")
                }
                val src = resp.body?.source() ?: error("引擎返回空响应")
                var event = ""
                var image: String? = null
                var meta = JSONObject()
                while (image == null) {
                    val line = src.readUtf8Line() ?: break
                    val r = ImageEngineLogic.sseLine(line, event)
                    event = r.first
                    val obj = r.second ?: continue
                    if (obj.optString("type") == "error" || event == "error") {
                        error("引擎报错：${obj.optString("message").ifBlank { "未知" }}")
                    }
                    if (obj.optString("type") == "complete" || event == "complete") {
                        image = obj.optString("image")
                        meta = obj
                    } else {
                        val step = obj.optInt("step", -1)
                        val total = obj.optInt("total", -1)
                        if (step > 0) onProgress("出图中 · $step/$total 步")
                    }
                }
                if (image.isNullOrBlank()) error("SSE 流结束但没收到图像 · ${lastErr.ifBlank { lastLog().takeLast(200) }}")
                val bytes = Base64.decode(image, Base64.DEFAULT)
                if (bytes.size < 1024) error("图像数据异常（${bytes.size} 字节）")
                bytes
            }
        }
    }

    /** 按目标长边采样解码；不传 maxSide 时保持全尺寸。OOM 自动加倍采样重试。 */
    fun decode(bytes: ByteArray, maxSide: Int = 0): ImageBitmap? = runCatching {
        decodeBitmap(bytes, maxSide)?.asImageBitmap()
    }.getOrNull()

    internal fun decodeBitmap(
        bytes: ByteArray,
        maxSide: Int = 0,
        applyExif: Boolean = true,
    ): Bitmap? {
        if (bytes.isEmpty()) return null
        val bound = BitmapFactory.Options().apply { inJustDecodeBounds = true }
        BitmapFactory.decodeByteArray(bytes, 0, bytes.size, bound)
        if (bound.outWidth <= 0 || bound.outHeight <= 0) return null
        val opaque = ImageDecodeLogic.isJpeg(bytes)
        var sample = ImageDecodeLogic.sampleSize(bound.outWidth, bound.outHeight, maxSide)
        while (true) {
            val opt = BitmapFactory.Options().apply {
                inSampleSize = sample
                inPreferredConfig = if (ImageDecodeLogic.use565(opaque, maxSide))
                    Bitmap.Config.RGB_565 else Bitmap.Config.ARGB_8888
            }
            val bmp = runCatching {
                BitmapFactory.decodeByteArray(bytes, 0, bytes.size, opt)
            }.getOrNull()
            if (bmp != null) {
                return if (applyExif) applyOrientation(bmp, ImageDecodeLogic.exifOrientation(bytes))
                else bmp
            }
            if (sample >= ImageDecodeLogic.MAX_SAMPLE) return null
            sample *= 2
        }
    }

    internal fun applyOrientation(bmp: Bitmap, orientation: Int): Bitmap {
        if (orientation == 1) return bmp
        val m = Matrix()
        when (orientation) {
            2 -> m.postScale(-1f, 1f)
            3 -> m.postRotate(180f)
            4 -> m.postScale(1f, -1f)
            5 -> { m.postRotate(90f); m.postScale(1f, -1f) }
            6 -> m.postRotate(90f)
            7 -> { m.postRotate(270f); m.postScale(1f, -1f) }
            8 -> m.postRotate(270f)
            else -> return bmp
        }
        val out = Bitmap.createBitmap(bmp, 0, 0, bmp.width, bmp.height, m, true)
        if (out !== bmp) bmp.recycle()
        return out
    }

    /** 把编码图片解成裸 RGB（长度 w*h*3），喂给 native /upscale；逐行读取避免整图 ARGB 拷贝。 */
    internal fun rgbBytes(bytes: ByteArray): ByteArray? = runCatching {
        // 放大协议按调用方传入的 w×h 解释裸 RGB，故不套 EXIF 旋转以免尺寸错位。
        val bmp = decodeBitmap(bytes, applyExif = false) ?: return null
        try {
            val w = bmp.width; val h = bmp.height
            val rgb = ByteArray(w * h * 3)
            val row = IntArray(w)
            var off = 0
            for (y in 0 until h) {
                bmp.getPixels(row, 0, w, 0, y, w, 1)
                off = ImageDecodeLogic.appendRgbRow(row, rgb, off)
            }
            rgb
        } finally {
            bmp.recycle()
        }
    }.getOrNull()

    // ---------- 4× 放大（独立 upscaler_mode 服务） ----------

    fun upscalePort(ctx: Context): Int =
        if (sp(ctx).contains("upscale_port")) sp(ctx).getInt("upscale_port", DEFAULT_UPSCALE_PORT)
        else ImageEngineLogic.upscalePortFor(port(ctx))

    /** 本机已装的放大权重：models 目录下每个 upscaler 前缀子目录里的 upscaler.bin。 */
    fun upscalers(ctx: Context): List<File> = runCatching {
        val md = File(root(ctx), "models")
        md.listFiles { f -> f.isDirectory && ImageEngineLogic.isUpscalerDir(f.name) }
            ?.mapNotNull { d -> File(d, "upscaler.bin").takeIf { it.isFile } }
            ?.sortedBy { it.parentFile?.name } ?: emptyList()
    }.getOrDefault(emptyList())

    private fun upNote(line: String) {
        synchronized(upLogLines) {
            upLogLines.addLast(line.take(300))
            while (upLogLines.size > 60) upLogLines.removeFirst()
        }
    }

    private fun upHealth(p: Int): Boolean = runCatching {
        client.newCall(Request.Builder().url("http://127.0.0.1:$p/health").get().build())
            .execute().use { it.isSuccessful }
    }.getOrDefault(false)

    /** 放大服务没在跑就拉起；已在跑就复用（热复用不重启，实测 4s 放大）。 */
    private fun ensureUpscaler(ctx: Context): Result<Int> {
        val p = upscalePort(ctx)
        if (upProcess?.isAlive == true && upHealth(p)) return Result.success(p)
        runCatching { upProcess?.destroyForcibly() }
        upProcess = null
        val weight = upscalers(ctx).firstOrNull()
            ?: return Result.failure(IllegalStateException(
                "没找到放大权重 models/upscaler_*/upscaler.bin（约 24MB，需先下载）"))
        val exe = File(ctx.applicationInfo.nativeLibraryDir, ImageEngineLogic.EXEC_SD)
        if (!exe.isFile) return Result.failure(IllegalStateException("APK 里没有出图引擎 ${exe.name}"))
        val qnn = qnnDir(ctx)
        val cmd = mutableListOf(
            exe.absolutePath, "--upscaler_mode",
            "--lib_dir", qnn,
            "--port", p.toString(), "--listen_all",
        )
        synchronized(upLogLines) { upLogLines.clear() }
        val proc = runCatching {
            val pb = ProcessBuilder(cmd)
            pb.environment()["LD_LIBRARY_PATH"] =
                listOf(ctx.applicationInfo.nativeLibraryDir, qnn, "/vendor/lib64", "/system/lib64").joinToString(":")
            pb.environment()["ADSP_LIBRARY_PATH"] =
                "$qnn;/vendor/dsp/cdsp;/vendor/lib/rfsa/adsp;/system/lib/rfsa/adsp;"
            pb.environment()["DSP_LIBRARY_PATH"] = "$qnn;/vendor/dsp/cdsp"
            pb.redirectErrorStream(true)
            pb.start()
        }.getOrElse { return Result.failure(IllegalStateException("拉不起放大服务：${it.message}")) }
        upProcess = proc
        Thread {
            runCatching {
                proc.inputStream.bufferedReader().use { r ->
                    while (true) upNote(r.readLine() ?: break)
                }
            }
        }.apply { isDaemon = true; name = "tw-img-upscale-log" }.start()
        val deadline = System.currentTimeMillis() + 30_000
        while (System.currentTimeMillis() < deadline) {
            if (!proc.isAlive) return Result.failure(IllegalStateException(
                "放大服务进程退出 · ${upLogLines.takeLast(5).joinToString(" / ")}"))
            if (upHealth(p)) return Result.success(p)
            Thread.sleep(500)
        }
        return Result.failure(IllegalStateException("放大服务 30s 内没就绪"))
    }

    /**
     * 手机 NPU 4× 放大。body 是裸 RGB 字节（长度 = w*h*3），
     * 尺寸与权重路径走 header，回 image/jpeg。不传 prompt，不吃 HTP。
     */
    suspend fun upscale(
        ctx: Context,
        bytes: ByteArray,
        w: Int, h: Int,
        onProgress: (String) -> Unit = {},
    ): Result<Pair<ByteArray, Pair<Int, Int>>> = withContext(Dispatchers.IO) {
        val started = ensureUpscaler(ctx)
        if (started.isFailure) return@withContext Result.failure(
            started.exceptionOrNull() ?: IllegalStateException("放大服务没起来"))
        val p = started.getOrThrow()
        val weight = upscalers(ctx).firstOrNull()
            ?: return@withContext Result.failure(IllegalStateException("没有放大权重"))
        val rgb = rgbBytes(bytes)
            ?: return@withContext Result.failure(IllegalStateException("解码原图失败，无法取 RGB"))
        if (rgb.size != w * h * 3) return@withContext Result.failure(IllegalStateException(
            "RGB 字节数 ${rgb.size} ≠ ${w}×${h}×3"))
        onProgress("放大中 · NPU 4× …")
        val req = Request.Builder()
            .url("http://127.0.0.1:$p/upscale")
            .post(rgb.toRequestBody("application/octet-stream".toMediaType()))
            .header("X-Image-Width", w.toString())
            .header("X-Image-Height", h.toString())
            .header("X-Upscaler-Path", weight.absolutePath)
            .build()
        runCatching {
            client.newCall(req).execute().use { resp ->
                if (!resp.isSuccessful) error("放大 HTTP ${resp.code} · ${resp.body?.string()?.take(200).orEmpty()}")
                val out = resp.body?.bytes() ?: error("放大返回空 body")
                if (out.size < 1024) error("放大图异常（${out.size} 字节）")
                val (ow, oh) = ImageEngineLogic.upscaledSize(w, h,
                    resp.header("X-Output-Width"), resp.header("X-Output-Height"))
                out to (ow to oh)
            }
        }
    }

    fun stopUpscaler() {
        runCatching { upProcess?.destroyForcibly() }
        upProcess = null
    }

    /** 保存到系统相册；失败就退回 App 私有 Pictures 目录，不让图丢。 */
    fun save(ctx: Context, bytes: ByteArray): Result<String> = runCatching {
        val name = "tianwang_${System.currentTimeMillis()}.png"
        val values = ContentValues().apply {
            put(MediaStore.Images.Media.DISPLAY_NAME, name)
            put(MediaStore.Images.Media.MIME_TYPE, "image/png")
            put(MediaStore.Images.Media.RELATIVE_PATH,
                Environment.DIRECTORY_PICTURES + "/Tianwang")
        }
        val uri = ctx.contentResolver.insert(MediaStore.Images.Media.EXTERNAL_CONTENT_URI, values)
        if (uri != null) {
            ctx.contentResolver.openOutputStream(uri)?.use { it.write(bytes) }
                ?: error("打不开相册输出流")
            "相册/Pictures/Tianwang/$name"
        } else {
            val dir = File(ctx.getExternalFilesDir(Environment.DIRECTORY_PICTURES), "Tianwang")
            dir.mkdirs()
            File(dir, name).writeBytes(bytes)
            dir.absolutePath + "/$name"
        }
    }
}

/** 纯逻辑：patch 规则、请求体、SSE 行解析、风格预设，全部可 JVM 单测。 */
object ImageEngineLogic {

    const val EXEC_SD = "libstable_diffusion_core.so"
    const val EXEC_DIT = "libdit_engine.so"

    /** 与服务端 fleet/engine.py 的 SD_TYPES / DIT_TYPES 逐字对齐，两端不许分叉。 */
    val SD_TYPES = listOf("sd15cpu", "sd15npu", "sdxl", "sdxlmnn", "anima")
    val DIT_TYPES = listOf("zimage", "klein", "qwen21", "krea2turbo")
    val ALL_TYPES: List<String> = SD_TYPES + DIT_TYPES

    /** DiT 系用 libdit_engine.so，SD 系用 libstable_diffusion_core.so。 */
    fun execFor(type: String): String =
        if (type.trim().lowercase() in DIT_TYPES) EXEC_DIT else EXEC_SD

    fun isKnownType(type: String): Boolean = type.trim().lowercase() in ALL_TYPES

    /**
     * 模型目录判定：SD 系必须有 unet.bin；DiT 系权重名未知，认任意 *.bin。
     * upscaler_* 排除（那是放大权重，不是底模）。
     */
    fun isModelDir(dir: File): Boolean {
        if (!dir.isDirectory || isUpscalerDir(dir.name)) return false
        if (File(dir, "unet.bin").isFile) return true
        return dir.listFiles { f -> f.isFile && f.name.endsWith(".bin", ignoreCase = true) }
            ?.isNotEmpty() == true
    }

    /**
     * 风格预设：只加风格词，不改用户语义；空风格原样透传。
     * 与电脑端 image_gen_runner.py 的 STYLES 逐字对齐——两端出同一个风格。
     * pos 追加到正向词（已含则不重复），neg 逗号切分、忽略大小写去重合并。
     */
    data class Style(val pos: String, val neg: String, val doc: String)

    val STYLES: Map<String, Style> = linkedMapOf(
        "photo" to Style(
            "photorealistic, sharp focus, natural lighting, high detail",
            "cartoon, anime, painting, illustration, 3d render",
            "写实摄影：自然光、锐利细节"),
        "anime" to Style(
            "anime style, clean lineart, vibrant colors, cel shading",
            "photorealistic, photo, 3d render, realistic",
            "动漫赛璐璐：干净线稿、鲜明配色"),
        "ink" to Style(
            "chinese ink painting, sumi-e, brush strokes, rice paper texture, minimalist",
            "photorealistic, 3d render, vibrant colors, anime",
            "水墨国风：笔触、宣纸质感、留白"),
        "render3d" to Style(
            "3d render, octane render, soft studio lighting, high detail",
            "2d, sketch, flat, photo, painting",
            "3D 渲染：棚拍柔光、立体质感"),
        "flat" to Style(
            "flat illustration, vector art, simple shapes, bold colors, clean background",
            "photorealistic, 3d render, gradient, texture, photo",
            "扁平插画：矢量色块、简洁背景"),
    )

    /** 把风格词拼进提示词，返回 (prompt, negative)。未知风格抛异常，不静默忽略。 */
    fun applyStyle(prompt: String, negative: String, style: String?): Pair<String, String> {
        if (style.isNullOrBlank()) return prompt to negative
        val s = STYLES[style.trim().lowercase()]
            ?: throw IllegalArgumentException("未知风格 $style，可选：${STYLES.keys.sorted().joinToString(", ")}")
        var p = prompt.trim()
        if (s.pos.isNotBlank() && !p.contains(s.pos, ignoreCase = true)) {
            p = if (p.isEmpty()) s.pos else "$p, ${s.pos}"
        }
        val have = negative.split(',').map { it.trim().lowercase() }.filter { it.isNotEmpty() }.toSet()
        val add = s.neg.split(',').map { it.trim() }
            .filter { it.isNotEmpty() && !have.contains(it.lowercase()) }
        var n = negative.trim()
        if (add.isNotEmpty()) n = if (n.isEmpty()) add.joinToString(", ") else "$n, ${add.joinToString(", ")}"
        return p to n
    }

    /** 放大服务端口：生成口 +1，且夹在合法范围（避免与生成口撞、避免越界）。 */
    fun upscalePortFor(genPort: Int): Int = (genPort + 1).coerceIn(1024, 65535)

    /** upscaler 请求的 header（纯拼装，裸 RGB 协议）。权重路径与尺寸由调用方给。 */
    fun upscaleHeaders(w: Int, h: Int, weightPath: String): Map<String, String> = mapOf(
        "Content-Type" to "application/octet-stream",
        "X-Image-Width" to w.toString(),
        "X-Image-Height" to h.toString(),
        "X-Upscaler-Path" to weightPath,
    )

    /** 服务端没回 header 时的兜底尺寸：4×。 */
    fun upscaledSize(w: Int, h: Int, headerW: String?, headerH: String?): Pair<Int, Int> =
        (headerW?.toIntOrNull() ?: w * 4) to (headerH?.toIntOrNull() ?: h * 4)

    /** 判断一个模型目录是不是放大权重目录（upscaler_* 前缀，不混进底模）。 */
    fun isUpscalerDir(name: String): Boolean = name.startsWith("upscaler")

    /** "768" → 768×768；"512x768" → 512×768；别的返回 null。 */
    fun parsePatchName(stem: String): Pair<Int, Int>? {
        val s = stem.trim()
        val parts = s.split('x', 'X')
        return when {
            parts.size == 1 && parts[0].toIntOrNull() != null ->
                parts[0].toInt() to parts[0].toInt()
            parts.size == 2 && parts[0].toIntOrNull() != null && parts[1].toIntOrNull() != null ->
                parts[0].toInt() to parts[1].toInt()
            else -> null
        }
    }

    /** 512×512 用模型自带的 unet.bin，不需要 patch；其余按文件挑，没有就返回 null（宁可不出噪声图）。 */
    fun patchFor(modelDir: File, w: Int, h: Int): File? {
        if (w == 512 && h == 512) return null
        val exact = File(modelDir, "${w}x${h}.patch")
        if (exact.isFile) return exact
        if (w == h) {
            val square = File(modelDir, "$w.patch")
            if (square.isFile) return square
        }
        return null
    }

    /** img2img 时传 base64 PNG 与去噪强度；两者均为 null 时与文生图请求逐字一致。 */
    fun payload(
        prompt: String, negative: String, w: Int, h: Int,
        steps: Int, cfg: Float, seed: Long,
        image: String? = null,
        denoiseStrength: Double? = null,
    ): String = JSONObject().apply {
        put("prompt", prompt)
        put("negative_prompt", negative)
        put("steps", steps.coerceIn(1, 50))
        put("cfg", cfg)
        put("width", w)
        put("height", h)
        put("output_format", "png")
        put("show_diffusion_process", false)
        if (seed >= 0) put("seed", seed)
        if (!image.isNullOrBlank()) put("image", image)
        if (denoiseStrength != null) put("denoise_strength", denoiseStrength.coerceIn(0.0, 1.0))
    }.toString()

    /**
     * 解析一行 SSE。返回 (当前 event, data 里的 JSON 或 null)。
     * 非 data 行也要把 event 带下去，complete/error 靠 event 名判断。
     */
    fun sseLine(line: String, event: String): Pair<String, JSONObject?> {
        val s = line.trimEnd('\r')
        return when {
            s.startsWith("event:") -> s.substring(6).trim() to null
            !s.startsWith("data:") -> event to null
            else -> {
                val raw = s.substring(5).trim()
                if (raw.isBlank() || raw == "[DONE]") event to null
                else event to runCatching { JSONObject(raw) }.getOrNull()
            }
        }
    }
}

/** 纯逻辑：采样率、像素格式、EXIF 方向、缓存键与 RGB 行打包，可 JVM 单测。 */
object ImageDecodeLogic {

    const val MAX_SAMPLE = 64
    const val CARD_MAX_SIDE = 800
    const val LIGHTBOX_MAX_SIDE = 1600

    /** 按目标长边计算 2 的幂采样率；maxSide<=0 或异常宽高返回 1。 */
    fun sampleSize(srcW: Int, srcH: Int, maxSide: Int): Int {
        if (maxSide <= 0 || srcW <= 0 || srcH <= 0) return 1
        val longest = maxOf(srcW, srcH)
        var s = 1
        while (s < MAX_SAMPLE && longest / s > maxSide) s *= 2
        return s
    }

    /** 采样后尺寸上界，用于内存预算估算。 */
    fun decodedSize(srcW: Int, srcH: Int, sample: Int): Pair<Int, Int> {
        val s = sample.coerceIn(1, MAX_SAMPLE)
        return ((srcW + s - 1) / s) to ((srcH + s - 1) / s)
    }

    fun isJpeg(bytes: ByteArray): Boolean =
        bytes.size >= 3 &&
            bytes[0] == 0xFF.toByte() &&
            bytes[1] == 0xD8.toByte() &&
            bytes[2] == 0xFF.toByte()

    /** 不透明 JPEG 缩略图用 RGB_565，像素内存减半；带透明或大图保真。 */
    fun use565(isJpeg: Boolean, maxSide: Int): Boolean = isJpeg && maxSide in 1..1024

    fun sha1Hex(s: String): String =
        MessageDigest.getInstance("SHA-1").digest(s.toByteArray(Charsets.UTF_8))
            .joinToString("") { "%02x".format(it) }

    /** 磁盘缓存按原始 URL 索引，跨尺寸复用同一份编码字节。 */
    fun diskKey(url: String): String = sha1Hex(url)

    /** 内存缓存键纳入目标长边，避免卡片缩略图与全屏图互相覆盖。 */
    fun memKey(url: String, maxSide: Int): String = sha1Hex("$url#$maxSide")

    /** JPEG APP1 Exif 的 Orientation；非 JPEG 或无 EXIF 返回 1。 */
    fun exifOrientation(bytes: ByteArray): Int {
        if (!isJpeg(bytes)) return 1
        var p = 2
        val n = bytes.size
        while (p + 4 <= n) {
            if (bytes[p] != 0xFF.toByte()) { p++; continue }
            while (p < n && bytes[p] == 0xFF.toByte()) p++
            if (p >= n) break
            val marker = bytes[p++].toInt() and 0xFF
            if (marker == 0xD9 || marker == 0xDA) break
            if (marker == 0x01 || marker in 0xD0..0xD7) continue
            if (p + 2 > n) break
            val len = ((bytes[p].toInt() and 0xFF) shl 8) or (bytes[p + 1].toInt() and 0xFF)
            if (len < 2 || p + len > n) break
            val seg = p + 2
            val segLen = len - 2
            if (marker == 0xE1 && segLen >= 8 &&
                bytes[seg] == 'E'.code.toByte() && bytes[seg + 1] == 'x'.code.toByte() &&
                bytes[seg + 2] == 'i'.code.toByte() && bytes[seg + 3] == 'f'.code.toByte() &&
                bytes[seg + 4] == 0.toByte() && bytes[seg + 5] == 0.toByte()
            ) {
                return readExifOrientation(bytes, seg + 6, seg + segLen)
            }
            p += len
        }
        return 1
    }

    private fun readExifOrientation(b: ByteArray, start: Int, end: Int): Int {
        if (start + 8 > end) return 1
        val le = b[start] == 'I'.code.toByte() && b[start + 1] == 'I'.code.toByte()
        val be = b[start] == 'M'.code.toByte() && b[start + 1] == 'M'.code.toByte()
        if (!le && !be) return 1
        fun u16(i: Int): Int =
            if (le) (b[i].toInt() and 0xFF) or ((b[i + 1].toInt() and 0xFF) shl 8)
            else ((b[i].toInt() and 0xFF) shl 8) or (b[i + 1].toInt() and 0xFF)
        fun u32(i: Int): Long =
            if (le) (b[i].toLong() and 0xFF) or ((b[i + 1].toLong() and 0xFF) shl 8) or
                ((b[i + 2].toLong() and 0xFF) shl 16) or ((b[i + 3].toLong() and 0xFF) shl 24)
            else ((b[i].toLong() and 0xFF) shl 24) or ((b[i + 1].toLong() and 0xFF) shl 16) or
                ((b[i + 2].toLong() and 0xFF) shl 8) or (b[i + 3].toLong() and 0xFF)
        if (u16(start + 2) != 42) return 1
        val offset = u32(start + 4)
        if (offset < 0 || offset > (end - start - 2).toLong()) return 1
        val ifd = start + offset.toInt()
        val count = min(u16(ifd), 512)
        for (i in 0 until count) {
            val e = ifd + 2 + i * 12
            if (e + 12 > end) break
            if (u16(e) == 0x0112) {
                val v = u16(e + 8)
                return if (v in 1..8) v else 1
            }
        }
        return 1
    }

    fun needsSwap(orientation: Int): Boolean = orientation in 5..8

    /** 把一行 ARGB 打包进裸 RGB 输出，返回新偏移。 */
    fun appendRgbRow(argb: IntArray, out: ByteArray, offset: Int): Int {
        var o = offset
        for (px in argb) {
            out[o++] = (px shr 16 and 0xFF).toByte()
            out[o++] = (px shr 8 and 0xFF).toByte()
            out[o++] = (px and 0xFF).toByte()
        }
        return o
    }
}
