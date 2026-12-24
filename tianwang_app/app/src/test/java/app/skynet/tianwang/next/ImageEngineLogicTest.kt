package app.skynet.tianwang.next

import org.json.JSONObject
import org.junit.Assert.assertEquals
import org.junit.Assert.assertFalse
import org.junit.Assert.assertNotEquals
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
    fun 文生图payload不含img2img键_仅img2img写入() {
        val t2t = JSONObject(ImageEngineLogic.payload("a cat", "blurry", 512, 512, 12, 7f, -1))
        assertFalse(t2t.has("image"))
        assertFalse(t2t.has("denoise_strength"))
        // 显式传 null / 空串也不写键，文生图路径逐字不变
        val t2tNull = JSONObject(ImageEngineLogic.payload(
            "a cat", "blurry", 512, 512, 12, 7f, -1, image = null, denoiseStrength = null))
        assertEquals(t2t.toString(), t2tNull.toString())
        val t2tBlank = JSONObject(ImageEngineLogic.payload(
            "a cat", "blurry", 512, 512, 12, 7f, -1, image = "  ", denoiseStrength = null))
        assertFalse(t2tBlank.has("image"))
        assertFalse(t2tBlank.has("denoise_strength"))

        val i2i = JSONObject(ImageEngineLogic.payload(
            "a cat", "blurry", 512, 768, 8, 7f, 7,
            image = "iVBORw0KGgo=", denoiseStrength = 0.28))
        assertEquals("iVBORw0KGgo=", i2i.getString("image"))
        assertEquals(0.28, i2i.getDouble("denoise_strength"), 1e-9)
        assertEquals(7L, i2i.getLong("seed"))
        assertEquals(512, i2i.getInt("width"))
        assertEquals(768, i2i.getInt("height"))
        // 强度夹紧到 0..1
        val clamped = JSONObject(ImageEngineLogic.payload(
            "a", "", 512, 512, 12, 7f, -1, image = "AAA", denoiseStrength = 2.5))
        assertEquals(1.0, clamped.getDouble("denoise_strength"), 1e-9)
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
            assertEquals(it, "libdit_engine.so", ImageEngineLogic.execFor(it))
            assertEquals(it, "libdit_engine.so", ImageEngineLogic.execFor(it.uppercase()))
        }
        ImageEngineLogic.SD_TYPES.forEach {
            assertEquals(it, "libstable_diffusion_core.so", ImageEngineLogic.execFor(it))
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

    @Test
    fun 采样率按目标长边计算且夹紧上限() {
        assertEquals(1, ImageDecodeLogic.sampleSize(800, 600, 800))
        assertEquals(2, ImageDecodeLogic.sampleSize(1200, 900, 800))
        assertEquals(4, ImageDecodeLogic.sampleSize(3000, 2000, 800))
        assertEquals(16, ImageDecodeLogic.sampleSize(12000, 8000, 800))
        assertEquals(64, ImageDecodeLogic.sampleSize(Int.MAX_VALUE, 100, 800))
        assertEquals(64, ImageDecodeLogic.sampleSize(100, 100, 1))
        // 异常宽高与不限制目标时不做缩放
        assertEquals(1, ImageDecodeLogic.sampleSize(0, 100, 800))
        assertEquals(1, ImageDecodeLogic.sampleSize(-10, 100, 800))
        assertEquals(1, ImageDecodeLogic.sampleSize(4000, 3000, 0))
        assertEquals(1, ImageDecodeLogic.sampleSize(4000, 3000, -1))
        assertEquals(500 to 350, ImageDecodeLogic.decodedSize(1000, 700, 2))
        assertEquals(501 to 351, ImageDecodeLogic.decodedSize(1001, 701, 2))
    }

    @Test
    fun 像素格式与内存预算() {
        val jpeg = byteArrayOf(0xFF.toByte(), 0xD8.toByte(), 0xFF.toByte(), 0xE0.toByte())
        val png = byteArrayOf(0x89.toByte(), 0x50.toByte(), 0x4E.toByte(), 0x47.toByte())
        assertTrue(ImageDecodeLogic.isJpeg(jpeg))
        assertFalse(ImageDecodeLogic.isJpeg(png))
        assertFalse(ImageDecodeLogic.isJpeg(byteArrayOf(0xFF.toByte(), 0xD8.toByte())))
        assertTrue(ImageDecodeLogic.use565(true, 800))
        assertTrue(ImageDecodeLogic.use565(true, 1024))
        assertFalse(ImageDecodeLogic.use565(true, 1600))
        assertFalse(ImageDecodeLogic.use565(true, 0))
        assertFalse(ImageDecodeLogic.use565(false, 800))
        // 4000×3000 卡片：原解码 48MB(ARGB8888) → 2幂采样8 + RGB565 = 0.375MB
        // 采样4 的长边 1000 仍超过 800 上限，因此必须是 8
        val s = ImageDecodeLogic.sampleSize(4000, 3000, 800)
        val (w, h) = ImageDecodeLogic.decodedSize(4000, 3000, s)
        val bpp = if (ImageDecodeLogic.use565(true, 800)) 2 else 4
        assertEquals(8, s)
        assertEquals(500 to 375, w to h)
        assertEquals(375_000L, (w.toLong() * h * bpp))
    }

    @Test
    fun 内存缓存键含尺寸且磁盘键稳定() {
        assertEquals(40, ImageDecodeLogic.diskKey("https://example.com/a.jpg").length)
        assertEquals(
            ImageDecodeLogic.diskKey("https://example.com/a.jpg"),
            ImageDecodeLogic.diskKey("https://example.com/a.jpg"))
        assertNotEquals(
            ImageDecodeLogic.diskKey("https://example.com/a.jpg"),
            ImageDecodeLogic.diskKey("https://example.com/b.jpg"))
        val card = ImageDecodeLogic.memKey("https://example.com/a.jpg", 800)
        val full = ImageDecodeLogic.memKey("https://example.com/a.jpg", 1600)
        assertNotEquals(card, full)
        assertNotEquals(card, ImageDecodeLogic.memKey("https://example.com/b.jpg", 800))
        assertEquals(card, ImageDecodeLogic.memKey("https://example.com/a.jpg", 800))
        assertNotEquals(ImageDecodeLogic.diskKey("https://example.com/a.jpg"), card)
    }

    @Test
    fun EXIF方向解析_大小端与非法值降级() {
        fun u16(b: ByteArray, i: Int, le: Boolean, v: Int) {
            b[i] = (v and 0xFF).toByte()
            b[i + 1] = (v shr 8).toByte()
            if (!le) {
                b[i] = (v shr 8).toByte()
                b[i + 1] = (v and 0xFF).toByte()
            }
        }
        fun u32(b: ByteArray, i: Int, le: Boolean, v: Int) {
            val bytes = if (le) listOf(v, v shr 8, v shr 16, v shr 24)
            else listOf(v shr 24, v shr 16, v shr 8, v)
            for (k in 0 until 4) b[i + k] = (bytes[k] and 0xFF).toByte()
        }
        fun jpeg(orientation: Int, le: Boolean): ByteArray {
            val tiff = ByteArray(26)
            tiff[0] = if (le) 'I'.code.toByte() else 'M'.code.toByte()
            tiff[1] = tiff[0]
            u16(tiff, 2, le, 42)
            u32(tiff, 4, le, 8)
            u16(tiff, 8, le, 1)          // IFD0 条目数
            u16(tiff, 10, le, 0x0112)    // Orientation
            u16(tiff, 12, le, 3)         // SHORT
            u32(tiff, 14, le, 1)
            u16(tiff, 18, le, orientation)
            val app1 = byteArrayOf(
                'E'.code.toByte(), 'x'.code.toByte(), 'i'.code.toByte(), 'f'.code.toByte(), 0, 0
            ) + tiff
            val seg = byteArrayOf(0xFF.toByte(), 0xE1.toByte()) +
                byteArrayOf(((app1.size + 2) shr 8).toByte(), ((app1.size + 2) and 0xFF).toByte()) +
                app1
            return byteArrayOf(0xFF.toByte(), 0xD8.toByte()) + seg +
                byteArrayOf(0xFF.toByte(), 0xD9.toByte())
        }
        for (o in 1..8) {
            assertEquals("LE $o", o, ImageDecodeLogic.exifOrientation(jpeg(o, true)))
            assertEquals("BE $o", o, ImageDecodeLogic.exifOrientation(jpeg(o, false)))
            assertEquals(o in 5..8, ImageDecodeLogic.needsSwap(o))
        }
        assertEquals(1, ImageDecodeLogic.exifOrientation(jpeg(9, true)))
        assertEquals(1, ImageDecodeLogic.exifOrientation(
            byteArrayOf(0xFF.toByte(), 0xD8.toByte(), 0xFF.toByte(), 0xD9.toByte())))
        assertEquals(1, ImageDecodeLogic.exifOrientation(byteArrayOf(1, 2, 3)))
        assertEquals(1, ImageDecodeLogic.exifOrientation(byteArrayOf()))
        // 截断的 APP1 不应越界
        val broken = jpeg(6, true).copyOfRange(0, 20)
        assertEquals(1, ImageDecodeLogic.exifOrientation(broken))
    }

    @Test
    fun RGB行打包通道顺序正确() {
        val argb = intArrayOf(
            (0xFF shl 24) or (0x12 shl 16) or (0x34 shl 8) or 0x56,
            (0xFF shl 24) or 0x0000789A
        )
        val out = ByteArray(8)
        val end = ImageDecodeLogic.appendRgbRow(argb, out, 2)
        assertEquals(8, end)
        assertEquals(listOf(0.toByte(), 0.toByte(), 0x12.toByte(), 0x34.toByte(),
            0x56.toByte(), 0x00.toByte(), 0x78.toByte(), 0x9A.toByte()), out.toList())
    }

    @Test
    fun cover裁切矩形与旧coverSize一致且不越界() {
        val c1 = PosterLogic.coverCrop(1024, 512, 512, 512)
        val c2 = PosterLogic.coverCrop(1024, 512, 512, 512)
        assertEquals(c1, c2)
        assertEquals(0, c1.top)
        assertEquals(512, c1.bottom - c1.top)
        assertEquals(512, c1.right - c1.left)
        assertTrue(c1.left in 0..1024 && c1.right in 0..1024)

        val c3 = PosterLogic.coverCrop(512, 1024, 512, 512)
        assertEquals(0, c3.left)
        assertEquals(512, c3.right)
        assertEquals(512, c3.bottom - c3.top)

        val c4 = PosterLogic.coverCrop(1080, 1350, 1080, 1350)
        assertEquals(PosterLogic.Crop(0, 0, 1080, 1350), c4)
        // 异常宽高不越界
        val c5 = PosterLogic.coverCrop(0, -3, 1080, 900)
        assertTrue(c5.right <= 1 && c5.bottom <= 1 && c5.left >= 0 && c5.top >= 0)
    }
}
