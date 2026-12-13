package app.skynet.tianwang.next

import org.json.JSONObject
import org.junit.Assert.assertEquals
import org.junit.Assert.assertFalse
import org.junit.Assert.assertNull
import org.junit.Assert.assertTrue
import org.junit.Test
import java.io.File
import java.nio.file.Files

/** 本机出图的纯逻辑：patch 命名、请求体、SSE 解析，不碰真机不联网。 */
class ImageEngineLogicTest {

    @Test
    fun patch文件名解析() {
        assertEquals(768 to 768, ImageEngineLogic.parsePatchName("768"))
        assertEquals(512 to 768, ImageEngineLogic.parsePatchName("512x768"))
        assertEquals(1024 to 768, ImageEngineLogic.parsePatchName("1024X768"))
        assertNull(ImageEngineLogic.parsePatchName("upscaler"))
        assertNull(ImageEngineLogic.parsePatchName("512x"))
    }

    @Test
    fun 非512必须带对应patch_没有就不硬跑() {
        val d = Files.createTempDirectory("tw-img").toFile()
        try {
            File(d, "512x768.patch").writeText("x")
            File(d, "768.patch").writeText("x")
            File(d, "1024x768.patch").writeText("x")
            assertNull(ImageEngineLogic.patchFor(d, 512, 512))
            assertEquals(File(d, "512x768.patch"), ImageEngineLogic.patchFor(d, 512, 768))
            assertEquals(File(d, "768.patch"), ImageEngineLogic.patchFor(d, 768, 768))
            assertEquals(File(d, "1024x768.patch"), ImageEngineLogic.patchFor(d, 1024, 768))
            // 拿不到 patch 就返回 null，宁可不出图也不出彩色噪声
            assertNull(ImageEngineLogic.patchFor(d, 640, 640))
            assertNull(ImageEngineLogic.patchFor(d, 768, 512))
        } finally {
            d.deleteRecursively()
        }
    }

    @Test
    fun 请求体字段与边界() {
        val o = JSONObject(ImageEngineLogic.payload("a cat", "blurry", 512, 768, 20, 7f, -1))
        assertEquals("a cat", o.getString("prompt"))
        assertEquals("blurry", o.getString("negative_prompt"))
        assertEquals("png", o.getString("output_format"))
        assertTrue(o.getInt("width") == 512 && o.getInt("height") == 768)
        assertTrue(o.getInt("steps") == 20)
        assertFalse(o.has("seed"))                 // -1 = 随机，不传 seed
        assertFalse(o.getBoolean("show_diffusion_process"))

        val o2 = JSONObject(ImageEngineLogic.payload("x", "", 512, 512, 999, 7f, 42))
        assertTrue(o2.getInt("steps") == 50)      // 上限夹紧
        assertTrue(o2.getLong("seed") == 42L)
    }

    @Test
    fun 风格空值原样透传() {
        assertEquals("a cat" to "blurry", ImageEngineLogic.applyStyle("a cat", "blurry", null))
        assertEquals("a cat" to "blurry", ImageEngineLogic.applyStyle("a cat", "blurry", ""))
        assertEquals("a cat" to "blurry", ImageEngineLogic.applyStyle("a cat", "blurry", "  "))
    }

    @Test
    fun 风格正向追加负向去重() {
        val (p, n) = ImageEngineLogic.applyStyle("a cat", "", "photo")
        assertTrue(p.startsWith("a cat, ") && p.contains("photorealistic"))
        assertTrue(n.contains("cartoon") && n.contains("anime"))
        // 用户已有负向词（大小写不同）不重复追加
        val (_, n2) = ImageEngineLogic.applyStyle("a cat", "Cartoon, watermark", "photo")
        assertEquals(1, n2.split(',').count { it.trim().lowercase() == "cartoon" })
        assertTrue(n2.contains("watermark"))
        // 正向已含风格词不重复
        val (p3, _) = ImageEngineLogic.applyStyle(
            "a cat, photorealistic, sharp focus, natural lighting, high detail", "", "photo")
        assertEquals(1, p3.lowercase().split("photorealistic").size - 1)
    }

    @Test
    fun 五种风格都在且未知风格报错列可选项() {
        assertEquals(setOf("photo", "anime", "ink", "render3d", "flat"), ImageEngineLogic.STYLES.keys)
        val (p, n) = ImageEngineLogic.applyStyle("a cat", "", "INK")
        assertTrue(p.contains("chinese ink painting") && n.contains("anime"))
        val e = runCatching { ImageEngineLogic.applyStyle("a cat", "", "nope") }.exceptionOrNull()
        assertTrue(e is IllegalArgumentException)
        assertTrue(e!!.message!!.contains("photo") && e.message!!.contains("anime"))
    }

    @Test
    fun 放大端口与权重目录规则() {
        assertEquals(8084, ImageEngineLogic.upscalePortFor(8083))
        assertEquals(1025, ImageEngineLogic.upscalePortFor(1024))
        assertTrue(ImageEngineLogic.isUpscalerDir("upscaler_realistic"))
        assertTrue(ImageEngineLogic.isUpscalerDir("upscaler_anime"))
        assertFalse(ImageEngineLogic.isUpscalerDir("absolutereality"))
        assertFalse(ImageEngineLogic.isUpscalerDir("anythingv5"))
    }

    @Test
    fun 放大请求header与尺寸兜底() {
        val hdr = ImageEngineLogic.upscaleHeaders(512, 768, "/data/upscaler.bin")
        assertEquals("512", hdr["X-Image-Width"])
        assertEquals("768", hdr["X-Image-Height"])
        assertEquals("/data/upscaler.bin", hdr["X-Upscaler-Path"])
        assertEquals("application/octet-stream", hdr["Content-Type"])
        // 服务端没回 header → 4× 兜底；回了就用权威值
        assertEquals(2048 to 3072, ImageEngineLogic.upscaledSize(512, 768, null, null))
        assertEquals(1900 to 2800, ImageEngineLogic.upscaledSize(512, 768, "1900", "2800"))
    }

    @Test
    fun SSE_complete与error能分辨() {
        var ev = ""
        val r1 = ImageEngineLogic.sseLine("event: complete", ev)
        ev = r1.first
        assertEquals("complete", ev)
        assertNull(r1.second)

        val r2 = ImageEngineLogic.sseLine(
            """data: {"type":"complete","image":"AAA","format":"png"}""", ev)
        assertEquals("AAA", r2.second?.optString("image"))
        assertEquals("png", r2.second?.optString("format"))

        assertNull(ImageEngineLogic.sseLine("data: [DONE]", ev).second)
        assertNull(ImageEngineLogic.sseLine(": ping", ev).second)
        assertNull(ImageEngineLogic.sseLine("", ev).second)

        val e1 = ImageEngineLogic.sseLine("event: error", "")
        assertEquals("error", e1.first)
        val e2 = ImageEngineLogic.sseLine("""data: {"type":"error","message":"PD denied"}""", e1.first)
        assertEquals("PD denied", e2.second?.optString("message"))
    }

    @Test
    fun 九种引擎类型与服务端对齐() {
        assertEquals(
            listOf("sd15cpu", "sd15npu", "sdxl", "sdxlmnn", "anima"),
            ImageEngineLogic.SD_TYPES)
        assertEquals(
            listOf("zimage", "klein", "qwen21", "krea2turbo"),
            ImageEngineLogic.DIT_TYPES)
        assertEquals(9, ImageEngineLogic.ALL_TYPES.size)
        assertEquals(9, ImageEngineLogic.ALL_TYPES.toSet().size) // 无重复
    }

    @Test
    fun DiT系选引擎二进制_SD系选另一个() {
        ImageEngineLogic.DIT_TYPES.forEach {
            assertEquals("libdit_engine.so", ImageEngineLogic.execFor(it), it)
            assertEquals("libdit_engine.so", ImageEngineLogic.execFor(it.uppercase()), it)
        }
        ImageEngineLogic.SD_TYPES.forEach {
            assertEquals("libstable_diffusion_core.so", ImageEngineLogic.execFor(it), it)
        }
        assertEquals("libstable_diffusion_core.so", ImageEngineLogic.execFor("未知类型"))
    }

    @Test
    fun 已知类型大小写与空白容错() {
        assertTrue(ImageEngineLogic.isKnownType("  SD15NPU  "))
        assertTrue(ImageEngineLogic.isKnownType("zimage"))
        assertFalse(ImageEngineLogic.isKnownType("sd15turbo"))
        assertFalse(ImageEngineLogic.isKnownType(""))
    }

    @Test
    fun 模型目录判定_SD认unet_DiT认任意bin_排除放大器() {
        val d = Files.createTempDirectory("tw-img-type").toFile()
        try {
            val sd = File(d, "sdmodel").apply { mkdirs() }
            File(sd, "unet.bin").writeText("x")
            assertTrue(ImageEngineLogic.isModelDir(sd))

            val dit = File(d, "zimage").apply { mkdirs() }
            File(dit, "some_dit_weight.bin").writeText("x")
            assertTrue(ImageEngineLogic.isModelDir(dit))

            val up = File(d, "upscaler_anime").apply { mkdirs() }
            File(up, "upscaler.bin").writeText("x")
            assertFalse(ImageEngineLogic.isModelDir(up)) // 放大器不是底模

            val empty = File(d, "empty").apply { mkdirs() }
            assertFalse(ImageEngineLogic.isModelDir(empty))
            assertFalse(ImageEngineLogic.isModelDir(File(d, "notexist")))
        } finally {
            d.deleteRecursively()
        }
    }

    @Test
    fun 成片版式表对齐服务端() {
        assertEquals(6, PosterLogic.LAYOUTS.size)
        assertEquals(1080 to 1440, PosterLogic.LAYOUTS["card"]!!.let { it.w to it.h })
        assertEquals(1920 to 1080, PosterLogic.LAYOUTS["wide"]!!.let { it.w to it.h })
        assertTrue(PosterLogic.LAYOUTS["full"]!!.full)
        assertFalse(PosterLogic.LAYOUTS["poster"]!!.full)
        assertTrue(PosterLogic.layoutNames().contains("story"))
    }

    @Test
    fun cover裁切尺寸按长边缩放() {
        assertEquals(1024 to 512, PosterLogic.coverSize(1024, 512, 512, 512))
        assertEquals(512 to 1024, PosterLogic.coverSize(512, 1024, 512, 512))
        assertEquals(1080 to 1350, PosterLogic.coverSize(1080, 1350, 1080, 1350))
    }

    @Test
    fun 强调色_彩色取簇_全灰退白() {
        fun argb(r: Int, g: Int, b: Int) = (0xFF shl 24) or (r shl 16) or (g shl 8) or b
        val grey = IntArray(64 * 64) { argb(128, 128, 128) }
        assertEquals(-1, PosterLogic.accent(grey))
        val warm = IntArray(64 * 64) { argb(230, 110, 60) }
        val ac = PosterLogic.accent(warm)
        val r = (ac shr 16) and 0xFF
        val b = ac and 0xFF
        assertTrue("强调色应偏暖 R=$r B=$b", r > b + 60)
    }

    @Test
    fun HLS往返不失真() {
        val samples = listOf(
            Triple(0.9, 0.2, 0.1), Triple(0.1, 0.5, 0.8), Triple(0.5, 0.5, 0.5)
        )
        for ((r, g, b) in samples) {
            val hls = PosterLogic.rgbToHls(r, g, b)
            val rgb = PosterLogic.hlsToRgb(hls[0], hls[1], hls[2])
            assertEquals(r * 255, rgb[0].toDouble(), 2.0)
            assertEquals(g * 255, rgb[1].toDouble(), 2.0)
            assertEquals(b * 255, rgb[2].toDouble(), 2.0)
        }
    }
}
