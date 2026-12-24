package app.skynet.tianwang.next

import android.content.Context
import android.content.pm.PackageManager
import android.os.Build
import org.json.JSONArray
import org.json.JSONObject
import java.io.File

/** 端侧扩散后端种类；探针只声明能力，不写死机型或某个产商的 SDK。 */
enum class DiffusionBackendKind { QNN_HTP, LITERT_NEUROPILOT, MNN_CPU, UNAVAILABLE }

/** 单个后端的能力与不可用原因（不可用原因必须能直接显示给用户，不说「加载失败」这类空话）。 */
data class BackendCapability(
    val kind: DiffusionBackendKind,
    val label: String,
    val reason: String,
    val ready: Boolean,
)

data class BackendProbeResult(
    val candidates: List<BackendCapability>,
    val preferred: BackendCapability?,
    val platform: String = "",
    val chipname: String = "",
    val vendor: VideoProbeLogic.ChipVendor = VideoProbeLogic.ChipVendor.UNKNOWN,
    val vulkanAvailable: Boolean = false,
) {
    val ready: Boolean get() = preferred?.ready == true
}

/**
 * 后端探测的纯逻辑：芯片映射、库判定、优先级排序，全部不碰 Android API，可直接 JVM 单测。
 * 优先级固定 QNN_HTP > LITERT_NEUROPILOT > MNN_CPU > UNAVAILABLE（与本机出图引擎一致）。
 */
object VideoProbeLogic {

    enum class ChipVendor { QUALCOMM, MEDIATEK, UNKNOWN }

    private val QNN_HTP_LIB = Regex("^libQnnHtp.*\\.so$", RegexOption.IGNORE_CASE)
    private val QNN_SYSTEM_LIB = "libQnnSystem.so"
    private val LITERT_LIB = Regex("^liblitert.*", RegexOption.IGNORE_CASE)
    private val MNN_LIB = Regex("^libmnn.*\\.so$", RegexOption.IGNORE_CASE)
    private const val SM_CHIP = "\\bsm\\d{4}\\b"
    private val MT_CHIP = Regex("mt69\\d\\d", RegexOption.IGNORE_CASE)

    fun isQnnHtpLib(name: String): Boolean = QNN_HTP_LIB.matches(name)
    fun isLiteRtLib(name: String): Boolean = LITERT_LIB.matches(name)
    fun isMnnLib(name: String): Boolean = MNN_LIB.matches(name)

    /** 只看 ro.board.platform / ro.chipname 这类公开属性：taro/sm8650/qcom → 高通，mt69xx → 联发科。 */
    fun vendorFor(platform: String?, chipname: String?): ChipVendor {
        val text = "${platform.orEmpty()} ${chipname.orEmpty()}".trim().lowercase()
        if (text.isEmpty()) return ChipVendor.UNKNOWN
        if (text.contains("qcom") || text.contains("taro") || text.contains("snapdragon") ||
            Regex(SM_CHIP).containsMatchIn(text)) return ChipVendor.QUALCOMM
        if (MT_CHIP.containsMatchIn(text) || text.contains("mediatek") ||
            text.contains("dimensity")) return ChipVendor.MEDIATEK
        return ChipVendor.UNKNOWN
    }

    fun priority(kind: DiffusionBackendKind): Int = when (kind) {
        DiffusionBackendKind.QNN_HTP -> 0
        DiffusionBackendKind.LITERT_NEUROPILOT -> 1
        DiffusionBackendKind.MNN_CPU -> 2
        DiffusionBackendKind.UNAVAILABLE -> 3
    }

    fun sortByPriority(caps: List<BackendCapability>): List<BackendCapability> =
        caps.sortedBy { priority(it.kind) }

    fun preferred(caps: List<BackendCapability>): BackendCapability? =
        sortByPriority(caps).firstOrNull { it.ready }

    /**
     * 由芯片属性 + 本机可见库名 + LiteRT NPU 反射结果 + Vulkan 能力推导候选列表。
     * 任何库缺失都要给出明确「未安装」原因，绝不静默退化成占位片。
     */
    fun classify(
        platform: String?,
        chipname: String?,
        libNames: Set<String>,
        litertNpuSupported: Boolean = false,
        vulkanAvailable: Boolean = false,
    ): BackendProbeResult {
        val vendor = vendorFor(platform, chipname)
        val qnnHtp = libNames.any(::isQnnHtpLib)
        val qnnSystem = libNames.any { it.equals(QNN_SYSTEM_LIB, ignoreCase = true) }
        val qnnReady = vendor == ChipVendor.QUALCOMM && qnnHtp && qnnSystem
        val litertReady = vendor == ChipVendor.MEDIATEK &&
            (litertNpuSupported || libNames.any(::isLiteRtLib))
        val mnnReady = libNames.any(::isMnnLib)

        val caps = mutableListOf(
            BackendCapability(
                kind = DiffusionBackendKind.QNN_HTP,
                label = "QNN HTP（高通 NPU）",
                reason = when {
                    vendor != ChipVendor.QUALCOMM ->
                        "非高通平台（platform=${platform.orEmpty()}, chipname=${chipname.orEmpty()}），QNN HTP 不可用"
                    !qnnHtp || !qnnSystem ->
                        "未安装 QNN 运行库（libQnnHtp / libQnnHtpV69 / libQnnSystem 缺失）"
                    else -> "高通平台 · QNN HTP 运行库已就位"
                },
                ready = qnnReady,
            ),
            BackendCapability(
                kind = DiffusionBackendKind.LITERT_NEUROPILOT,
                label = "LiteRT NeuroPilot（联发科 NPU）",
                reason = when {
                    vendor != ChipVendor.MEDIATEK -> "非联发科平台，LiteRT NeuroPilot 不适用"
                    !litertReady ->
                        "未安装 LiteRT NPU 运行库（liblitert* 与 NpuCompatibilityChecker.Mediatek 均不可用）"
                    else -> "联发科平台 · LiteRT NPU 已就位"
                },
                ready = litertReady,
            ),
            BackendCapability(
                kind = DiffusionBackendKind.MNN_CPU,
                label = if (vulkanAvailable) "MNN CPU + Vulkan" else "MNN CPU",
                reason = if (mnnReady)
                    "MNN 运行库已就位${if (vulkanAvailable) " · Vulkan 可用" else " · Vulkan 不可用"}"
                else "未安装 MNN CPU 运行库（libMNN.so 缺失）",
                ready = mnnReady,
            ),
        )
        val sorted = sortByPriority(caps).toMutableList()
        if (sorted.none { it.ready }) {
            sorted += BackendCapability(
                kind = DiffusionBackendKind.UNAVAILABLE,
                label = "无可用端侧扩散后端",
                reason = "本机没有可用的扩散后端：QNN HTP / LiteRT NeuroPilot / MNN CPU 均未安装或不适用" +
                    (if (vulkanAvailable) "" else "；Vulkan 不可用"),
                ready = false,
            )
        }
        return BackendProbeResult(
            candidates = sorted,
            preferred = preferred(sorted),
            platform = platform.orEmpty(),
            chipname = chipname.orEmpty(),
            vendor = vendor,
            vulkanAvailable = vulkanAvailable,
        )
    }

    internal fun encode(result: BackendProbeResult): String = JSONObject().apply {
        put("platform", result.platform)
        put("chipname", result.chipname)
        put("vendor", result.vendor.name)
        put("vulkan", result.vulkanAvailable)
        put("caps", JSONArray().apply {
            result.candidates.forEach { c ->
                put(JSONObject().apply {
                    put("kind", c.kind.name)
                    put("label", c.label)
                    put("reason", c.reason)
                    put("ready", c.ready)
                })
            }
        })
    }.toString()

    internal fun decode(raw: String): BackendProbeResult? = runCatching {
        val o = JSONObject(raw)
        val caps = mutableListOf<BackendCapability>()
        val arr = o.getJSONArray("caps")
        for (i in 0 until arr.length()) {
            val c = arr.getJSONObject(i)
            caps += BackendCapability(
                kind = DiffusionBackendKind.valueOf(c.getString("kind")),
                label = c.getString("label"),
                reason = c.getString("reason"),
                ready = c.getBoolean("ready"),
            )
        }
        BackendProbeResult(
            candidates = sortByPriority(caps),
            preferred = preferred(caps),
            platform = o.optString("platform"),
            chipname = o.optString("chipname"),
            vendor = runCatching { VideoProbeLogic.ChipVendor.valueOf(o.optString("vendor")) }
                .getOrDefault(ChipVendor.UNKNOWN),
            vulkanAvailable = o.optBoolean("vulkan"),
        )
    }.getOrNull()
}

/**
 * 后端无关探测层：只读系统属性 / 本机库文件 / 可选 LiteRT 反射，不加载任何 .so、
 * 不写死机型、不依赖新增 native 模型。结果缓存到 SharedPreferences，force=true 重探。
 */
object VideoBackendProbe {

    private const val PREF = "tianwang_video_probe"
    private const val KEY_CACHE = "result_v1"

    private fun sp(ctx: Context) = ctx.getSharedPreferences(PREF, Context.MODE_PRIVATE)

    fun cached(ctx: Context): BackendProbeResult? = runCatching {
        sp(ctx).getString(KEY_CACHE, "")?.takeIf { it.isNotBlank() }
            ?.let { VideoProbeLogic.decode(it) }
    }.getOrNull()

    fun clear(ctx: Context) {
        runCatching { sp(ctx).edit().remove(KEY_CACHE).apply() }
    }

    fun probe(ctx: Context, force: Boolean = false): BackendProbeResult {
        if (!force) cached(ctx)?.let { return it }
        val platform = readProp("ro.board.platform")
        val chipname = readProp("ro.chipname")
        val result = VideoProbeLogic.classify(
            platform = platform,
            chipname = chipname,
            libNames = scanLibs(ctx),
            litertNpuSupported = hasLiteRtNpu(),
            vulkanAvailable = hasVulkan(ctx),
        )
        runCatching { sp(ctx).edit().putString(KEY_CACHE, VideoProbeLogic.encode(result)).apply() }
        return result
    }

    private fun readProp(key: String): String {
        val viaReflect = runCatching {
            Class.forName("android.os.SystemProperties")
                .getMethod("get", String::class.java, String::class.java)
                .invoke(null, key, "") as? String
        }.getOrDefault("")
        if (!viaReflect.isNullOrBlank()) return viaReflect
        // 隐藏 API 被限制时的兜底：只取公开 Build 字段，不猜机型
        return when (key) {
            "ro.board.platform" -> runCatching { Build.BOARD }.getOrDefault("")
            "ro.chipname" -> runCatching { Build.HARDWARE }.getOrDefault("")
            else -> ""
        }
    }

    /** 枚举本机可见的 QNN / LiteRT / MNN 运行库文件名，不 dlopen，绝不因缺库崩溃。 */
    private fun scanLibs(ctx: Context): Set<String> {
        val dirs = listOfNotNull(
            runCatching { ctx.applicationInfo.nativeLibraryDir }.getOrNull(),
            runCatching { ImageEngine.qnnDir(ctx) }.getOrNull(),
            runCatching { File(ImageEngine.root(ctx), "runtime_libs").absolutePath }.getOrNull(),
            "/vendor/lib64", "/system/lib64", "/vendor/lib",
        )
        val out = mutableSetOf<String>()
        for (dir in dirs.distinct()) {
            runCatching {
                File(dir).listFiles { f ->
                    f.isFile && (f.name.startsWith("libQnn", ignoreCase = true) ||
                        f.name.startsWith("liblitert", ignoreCase = true) ||
                        f.name.startsWith("libmnn", ignoreCase = true))
                }?.forEach { out += it.name }
            }
        }
        return out
    }

    /** 反射探测可选 LiteRT NPU 兼容性检查器；没装就明确返回 false。 */
    private fun hasLiteRtNpu(): Boolean {
        val classes = listOf(
            "com.google.ai.edge.litert.NpuCompatibilityChecker\$Mediatek",
            "com.google.ai.edge.litert.gpu.NpuCompatibilityChecker\$Mediatek",
        )
        for (name in classes) {
            val ok = runCatching {
                val cls = Class.forName(name)
                val method = cls.getMethod("isDeviceSupported")
                (method.invoke(null) as? Boolean) == true
            }.getOrDefault(false)
            if (ok) return true
        }
        return false
    }

    private fun hasVulkan(ctx: Context): Boolean {
        val byFeature = runCatching {
            Build.VERSION.SDK_INT >= 26 &&
                (ctx.packageManager.hasSystemFeature(PackageManager.FEATURE_VULKAN_HARDWARE_COMPUTE) ||
                    ctx.packageManager.hasSystemFeature(PackageManager.FEATURE_VULKAN_HARDWARE_LEVEL) ||
                    ctx.packageManager.hasSystemFeature(PackageManager.FEATURE_VULKAN_HARDWARE_VERSION))
        }.getOrDefault(false)
        val byLib = File("/system/lib64/libvulkan.so").isFile ||
            File("/vendor/lib64/libvulkan.so").isFile
        return byFeature || byLib
    }
}
