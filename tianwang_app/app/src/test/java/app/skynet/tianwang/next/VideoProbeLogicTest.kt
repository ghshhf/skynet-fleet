package app.skynet.tianwang.next

import org.junit.Assert.assertEquals
import org.junit.Assert.assertFalse
import org.junit.Assert.assertNotNull
import org.junit.Assert.assertNull
import org.junit.Assert.assertTrue
import org.junit.Test

/** 后端探测纯逻辑：芯片映射、库检测、优先级排序与缓存编解码，不碰 Android API。 */
class VideoProbeLogicTest {

    @Test
    fun 芯片属性映射不写死机型() {
        val q = VideoProbeLogic.ChipVendor.QUALCOMM
        val m = VideoProbeLogic.ChipVendor.MEDIATEK
        val u = VideoProbeLogic.ChipVendor.UNKNOWN
        assertEquals(q, VideoProbeLogic.vendorFor("taro", "SM8650"))
        assertEquals(q, VideoProbeLogic.vendorFor("taro", ""))
        assertEquals(q, VideoProbeLogic.vendorFor("", "sm8650"))
        assertEquals(q, VideoProbeLogic.vendorFor("qcom", "snapdragon"))
        assertEquals(q, VideoProbeLogic.vendorFor("kalama", "sm8750"))
        assertEquals(m, VideoProbeLogic.vendorFor("mt6991", "Dimensity 9400"))
        assertEquals(m, VideoProbeLogic.vendorFor("mt6989", ""))
        assertEquals(m, VideoProbeLogic.vendorFor("", "MT6985"))
        assertEquals(u, VideoProbeLogic.vendorFor(null, null))
        assertEquals(u, VideoProbeLogic.vendorFor("", ""))
        assertEquals(u, VideoProbeLogic.vendorFor("exynos", "s5e9955"))
    }

    @Test
    fun 运行库文件名判定() {
        assertTrue(VideoProbeLogic.isQnnHtpLib("libQnnHtp.so"))
        assertTrue(VideoProbeLogic.isQnnHtpLib("libQnnHtpV69.so"))
        assertTrue(VideoProbeLogic.isQnnHtpLib("libQnnHtpV73.so"))
        assertFalse(VideoProbeLogic.isQnnHtpLib("libQnnSystem.so"))
        assertFalse(VideoProbeLogic.isQnnHtpLib("libQnnHtpV69Stub.txt"))
        assertTrue(VideoProbeLogic.isLiteRtLib("liblitert_npu.so"))
        assertTrue(VideoProbeLogic.isMnnLib("libMNN.so"))
        assertTrue(VideoProbeLogic.isMnnLib("libmnn_vulkan.so"))
        assertFalse(VideoProbeLogic.isMnnLib("libmnist.so"))
    }

    @Test
    fun 高通平台QNN齐全时首选QNN并按优先级排序() {
        val libs = setOf("libQnnHtp.so", "libQnnHtpV69.so", "libQnnSystem.so", "liblitert.so")
        val r = VideoProbeLogic.classify("taro", "sm8650", libs, vulkanAvailable = true)
        assertEquals(VideoProbeLogic.ChipVendor.QUALCOMM, r.vendor)
        assertEquals(
            listOf(DiffusionBackendKind.QNN_HTP, DiffusionBackendKind.LITERT_NEUROPILOT,
                DiffusionBackendKind.MNN_CPU),
            r.candidates.map { it.kind })
        assertEquals(DiffusionBackendKind.QNN_HTP, r.preferred?.kind)
        assertTrue(r.ready)
        assertNull(r.candidates.firstOrNull { it.kind == DiffusionBackendKind.UNAVAILABLE })
    }

    @Test
    fun 联发科平台LiteRT已装时首选LiteRT() {
        val r = VideoProbeLogic.classify(
            "mt6991", "", setOf("libQnnHtp.so", "libQnnSystem.so", "liblitert_npu.so"),
            litertNpuSupported = true)
        assertEquals(DiffusionBackendKind.LITERT_NEUROPILOT, r.preferred?.kind)
        assertFalse(r.candidates.first { it.kind == DiffusionBackendKind.QNN_HTP }.ready)
        assertTrue(r.candidates.first { it.kind == DiffusionBackendKind.LITERT_NEUROPILOT }.ready)
    }

    @Test
    fun 缺库明确报未安装而不是崩溃() {
        val r = VideoProbeLogic.classify("taro", "sm8650", emptySet())
        assertFalse(r.ready)
        assertNull(r.preferred)
        val qnn = r.candidates.first { it.kind == DiffusionBackendKind.QNN_HTP }
        assertFalse(qnn.ready)
        assertTrue(qnn.reason.contains("未安装"))
        val u = r.candidates.last()
        assertEquals(DiffusionBackendKind.UNAVAILABLE, u.kind)
        assertFalse(u.ready)
        assertFalse(u.reason.contains("UNAVAILABLE")) // reason 本身是解释，不带前缀
        assertTrue(u.reason.contains("未安装"))
    }

    @Test
    fun LiteRT反射不可用时给出未安装原因() {
        val r = VideoProbeLogic.classify("mt6989", "", emptySet(), litertNpuSupported = false)
        val litert = r.candidates.first { it.kind == DiffusionBackendKind.LITERT_NEUROPILOT }
        assertTrue(litert.reason.contains("未安装 LiteRT"))
        assertFalse(litert.ready)
    }

    @Test
    fun MNN兜底可用且反映Vulkan能力() {
        val r1 = VideoProbeLogic.classify("unknown", "unknown", setOf("libMNN.so"), vulkanAvailable = false)
        assertEquals(DiffusionBackendKind.MNN_CPU, r1.preferred?.kind)
        assertTrue(r1.preferred!!.label.contains("CPU"))
        assertFalse(r1.preferred!!.label.contains("Vulkan"))
        val r2 = VideoProbeLogic.classify("unknown", "unknown", setOf("libMNN.so"), vulkanAvailable = true)
        assertTrue(r2.preferred!!.label.contains("Vulkan"))
    }

    @Test
    fun 排序与首选独立可测() {
        val caps = listOf(
            BackendCapability(DiffusionBackendKind.MNN_CPU, "m", "ok", true),
            BackendCapability(DiffusionBackendKind.QNN_HTP, "q", "no", false),
            BackendCapability(DiffusionBackendKind.LITERT_NEUROPILOT, "l", "ok", true),
        )
        assertEquals(
            listOf(DiffusionBackendKind.QNN_HTP, DiffusionBackendKind.LITERT_NEUROPILOT,
                DiffusionBackendKind.MNN_CPU),
            VideoProbeLogic.sortByPriority(caps).map { it.kind })
        assertEquals(DiffusionBackendKind.LITERT_NEUROPILOT, VideoProbeLogic.preferred(caps)?.kind)
        assertNull(VideoProbeLogic.preferred(emptyList()))
    }

    @Test
    fun SharedPreferences缓存编解码往返() {
        val orig = VideoProbeLogic.classify("taro", "sm8650",
            setOf("libQnnHtp.so", "libQnnSystem.so", "libMNN.so"), vulkanAvailable = true)
        val decoded = VideoProbeLogic.decode(VideoProbeLogic.encode(orig))
        assertNotNull(decoded)
        assertEquals(orig.vendor, decoded!!.vendor)
        assertEquals(orig.platform, decoded.platform)
        assertEquals(orig.chipname, decoded.chipname)
        assertEquals(orig.vulkanAvailable, decoded.vulkanAvailable)
        assertEquals(orig.candidates.map { it.kind }, decoded.candidates.map { it.kind })
        assertEquals(orig.candidates.map { it.ready }, decoded.candidates.map { it.ready })
        assertEquals(orig.preferred?.kind, decoded.preferred?.kind)
        assertNull(VideoProbeLogic.decode("{bad json"))
    }
}
