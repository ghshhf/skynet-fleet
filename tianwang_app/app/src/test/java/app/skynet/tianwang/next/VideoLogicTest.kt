package app.skynet.tianwang.next

import org.junit.Assert.assertEquals
import org.junit.Assert.assertFalse
import org.junit.Assert.assertNotEquals
import org.junit.Assert.assertTrue
import org.junit.Test
import kotlin.math.abs

/** 帧链纯逻辑：时间线、仿射运镜、淡化、RGB 打包与 YUV 编码缓冲，不碰 Android API。 */
class VideoLogicTest {

    @Test
    fun 固定形状闸与PC侧FRAME_SIZES一致() {
        assertEquals(
            setOf(512 to 512, 768 to 768, 1024 to 1024,
                768 to 512, 512 to 768, 1024 to 768, 768 to 1024),
            VideoLogic.SUPPORTED_SIZES)
        assertEquals(7, VideoLogic.SUPPORTED_SIZES.size)
        assertTrue(VideoLogic.isSupportedSize(512, 512))
        assertFalse(VideoLogic.isSupportedSize(640, 640))
        assertEquals(512 to 768, VideoLogic.requireSupportedSize(512, 768))
        val e = runCatching { VideoLogic.requireSupportedSize(640, 360) }.exceptionOrNull()
        assertTrue(e is IllegalArgumentException)
        assertTrue(e!!.message!!.contains("640x360"))
    }

    @Test
    fun 关键帧时间线覆盖首尾且无随机性() {
        val a = VideoLogic.keyframeTimeline(3, 6, VideoLogic.CameraMotion.PUSH_IN)
        val b = VideoLogic.keyframeTimeline(3, 6, VideoLogic.CameraMotion.PUSH_IN)
        assertEquals(19, a.size)            // 3s × 6fps + 1（末尾正好落在 duration）
        assertEquals(a, b)                  // 纯函数，无随机性
        assertEquals(0f, a.first().timeSec, 1e-5f)
        assertEquals(3f, a.last().timeSec, 1e-5f)
        assertEquals(0f, a.first().progress, 1e-5f)
        assertEquals(1f, a.last().progress, 1e-5f)
        assertTrue(a.all { it.isKeyframe })
        assertTrue(a.zipWithNext().all { it.first.timeSec < it.second.timeSec })
        // 播放帧 24fps×3s = 72 帧，且不调模型
        val plays = VideoLogic.playbackTimeline(3, 24, VideoLogic.CameraMotion.PUSH_IN)
        assertEquals(72, plays.size)
        assertTrue(plays.none { it.isKeyframe })
        assertTrue(plays.all { it.timeSec < 3f })
    }

    @Test
    fun 运镜预设终点与PC侧motion对齐() {
        fun end(m: VideoLogic.CameraMotion) =
            VideoLogic.cameraAt(m, 1f)
        assertEquals(1.14f, end(VideoLogic.CameraMotion.PUSH_IN).scale, 1e-5f)
        assertEquals(0.88f, end(VideoLogic.CameraMotion.PULL_OUT).scale, 1e-5f)
        assertEquals(0.44f, end(VideoLogic.CameraMotion.PAN_LEFT).cx, 1e-5f)
        assertEquals(0.56f, end(VideoLogic.CameraMotion.PAN_RIGHT).cx, 1e-5f)
        assertEquals(0.455f, end(VideoLogic.CameraMotion.TILT_UP).cy, 1e-4f)
        assertEquals(0.545f, end(VideoLogic.CameraMotion.TILT_DOWN).cy, 1e-4f)
        assertTrue(end(VideoLogic.CameraMotion.ORBIT).rotationRad < 0f)
        // 起点一律恒等
        VideoLogic.CameraMotion.values().forEach {
            val c = VideoLogic.cameraAt(it, 0f)
            assertEquals(0.5f, c.cx, 1e-6f)
            assertEquals(0.5f, c.cy, 1e-6f)
            assertEquals(1f, c.scale, 1e-6f)
            assertEquals(0f, c.rotationRad, 1e-6f)
        }
    }

    @Test
    fun blendWeight单调端点与对称() {
        assertEquals(0f, VideoLogic.blendWeight(-1f), 1e-6f)
        assertEquals(0f, VideoLogic.blendWeight(0f), 1e-6f)
        assertEquals(0.5f, VideoLogic.blendWeight(0.5f), 1e-6f)
        assertEquals(1f, VideoLogic.blendWeight(1f), 1e-6f)
        assertEquals(1f, VideoLogic.blendWeight(2f), 1e-6f)
        var prev = -1f
        for (i in 0..100) {
            val v = VideoLogic.blendWeight(i / 100f)
            assertTrue(v >= prev)
            prev = v
        }
    }

    @Test
    fun 恒等计划给出恒等3x3仿射矩阵() {
        val identity = VideoLogic.FramePlan(0, 0f, 0f, VideoLogic.CameraState())
        val m = VideoLogic.motionMatrix(identity, 512, 512)
        assertEquals(9, m.size)
        val expect = floatArrayOf(1f, 0f, 0f, 0f, 1f, 0f, 0f, 0f, 1f)
        for (i in 0..8) assertEquals("m[$i]", expect[i], m[i], 1e-6f)
        assertTrue(VideoLogic.isFiniteMatrix(m))
    }

    @Test
    fun 推近矩阵参数与像素坐标只由输入决定() {
        val plan = VideoLogic.keyframeTimeline(3, 6, VideoLogic.CameraMotion.PUSH_IN).last()
        val m = VideoLogic.motionMatrix(plan, 512, 512)
        assertEquals(1f / 1.14f, m[0], 1e-5f)
        assertEquals(0f, m[1], 1e-6f)
        assertEquals(0f, m[3], 1e-6f)
        assertEquals(1f / 1.14f, m[4], 1e-5f)
        // 中心点 (256,256) 仍映到中心
        assertEquals(256f, m[0] * 256f + m[1] * 256f + m[2], 1e-4f)
        assertEquals(256f, m[3] * 256f + m[4] * 256f + m[5], 1e-4f)
        assertNotEquals(m.toList(), VideoLogic.motionMatrix(plan, 768, 768).toList())
    }

    @Test
    fun 两相机间仿射_from等于to时恒等且pad只平移输入坐标() {
        val c = VideoLogic.cameraAt(VideoLogic.CameraMotion.PUSH_IN, 0.5f)
        val p = VideoLogic.FramePlan(0, 0f, 0f, c)
        val m0 = VideoLogic.affineBetween(p, p, 512, 512, 0f)
        assertEquals(1f, m0[0], 1e-6f)
        assertEquals(0f, m0[2], 1e-6f)
        assertEquals(0f, m0[5], 1e-6f)
        val mPad = VideoLogic.affineBetween(p, p, 512, 512, 0.1f)
        assertEquals(51.2f, mPad[2], 1e-4f)
        assertEquals(51.2f, mPad[5], 1e-4f)
    }

    @Test
    fun frameRgb恒等采样与越界镜像不越界() {
        val w = 8; val h = 8
        val src = ByteArray(w * h * 3) { (it * 7 % 256).toByte() }
        val identity = VideoLogic.motionMatrix(
            VideoLogic.FramePlan(0, 0f, 0f, VideoLogic.CameraState()), w, h)
        val out = VideoLogic.frameRgb(src, w, h, identity, w, h, 0f)
        assertEquals(src.toList(), out.toList())

        // 放大 2 倍（输出去采中心 4×4）与镜像外扩都不越界、无黑边
        val zoom = VideoLogic.cameraAt(VideoLogic.CameraMotion.PUSH_IN, 1f)
        val m = VideoLogic.motionMatrix(
            VideoLogic.FramePlan(1, 1f, 1f, zoom), w, h)
        val padded = VideoLogic.frameRgb(src, w, h, m, w, h, VideoLogic.padRatio(VideoLogic.CameraMotion.PUSH_IN, 3))
        assertEquals(w * h * 3, padded.size)
        // 镜像外扩时拉远也不能出黑边：均匀源必须原样保留
        val uniform = ByteArray(w * h * 3) { 200.toByte() }
        val tl = VideoLogic.keyframeTimeline(3, 6, VideoLogic.CameraMotion.PULL_OUT)
        val outPad = VideoLogic.warpKeyframe(uniform, tl[0], tl.last(), w, h, 0.1f)
        assertEquals(uniform.toList(), outPad.toList())
    }

    @Test
    fun segmentAt分段与端点() {
        val tl = VideoLogic.keyframeTimeline(3, 6, VideoLogic.CameraMotion.PUSH_IN)
        assertEquals(0 to 0f, VideoLogic.segmentAt(tl, 0f))
        assertEquals(0 to 0f, VideoLogic.segmentAt(tl, tl.first().timeSec))
        val mid = VideoLogic.segmentAt(tl, 1.5f)
        assertEquals(8, mid.first)
        // t=1.5 正好是第 8 段终点（= 第 9 段起点，t=9/6），段内 alpha=1 等价于下一段 alpha=0
        assertEquals(1f, mid.second, 1e-5f)
        val half = VideoLogic.segmentAt(tl, (tl[8].timeSec + tl[9].timeSec) / 2f)
        assertEquals(8, half.first)
        assertEquals(0.5f, half.second, 1e-5f)
        assertEquals(tl.lastIndex - 1 to 1f, VideoLogic.segmentAt(tl, 3f))
    }

    @Test
    fun blendRgb与composePlaybackFrame端点() {
        val a = ByteArray(12) { 10.toByte() }
        val b = ByteArray(12) { 200.toByte() }
        assertEquals(a.toList(), VideoLogic.blendRgb(a, b, 0f).toList())
        assertEquals(b.toList(), VideoLogic.blendRgb(a, b, 1f).toList())
        assertEquals(105, VideoLogic.blendRgb(a, b, 0.5f)[0].toInt())

        val cam = VideoLogic.CameraState()
        val frame = VideoLogic.composePlaybackFrame(a, b, cam, cam, cam, 2, 2, 0f, 0f)
        assertEquals(a.toList(), frame.toList())
        val frame2 = VideoLogic.composePlaybackFrame(a, b, cam, cam, cam, 2, 2, 0f, 1f)
        assertEquals(b.toList(), frame2.toList())
    }

    @Test
    fun appendRgbRow复用ImageDecodeLogic行打包约定() {
        val argb = intArrayOf((0xFF shl 24) or (0x12 shl 16) or (0x34 shl 8) or 0x56)
        val out = ByteArray(3)
        assertEquals(3, VideoLogic.appendRgbRow(argb, out, 0))
        assertEquals(listOf(0x12.toByte(), 0x34.toByte(), 0x56.toByte()), out.toList())
        assertEquals(3, ImageDecodeLogic.appendRgbRow(argb, ByteArray(3), 0))
    }

    @Test
    fun rgbToArgb往返一致() {
        val w = 4; val h = 4
        val rgb = ByteArray(w * h * 3) { (it * 13 % 256).toByte() }
        val argb = VideoLogic.rgbToArgb(rgb, w, h)
        val back = ByteArray(w * h * 3)
        assertEquals(back.size, VideoLogic.appendRgbRow(argb, back, 0))
        assertEquals(rgb.toList(), back.toList())
    }

    @Test
    fun YUV缓冲尺寸与中性色正确() {
        val w = 4; val h = 4
        val grey = ByteArray(w * h * 3) { 128.toByte() }
        val nv12 = VideoLogic.rgbToNv12(grey, w, h)
        val i420 = VideoLogic.rgbToI420(grey, w, h)
        assertEquals(w * h * 3 / 2, nv12.size)
        assertEquals(w * h * 3 / 2, i420.size)
        // BT.601 limited range：16 + 219*128/255 ≈ 126，U/V = 128（Byte 有符号，按无符号比较）
        assertEquals(126, nv12[0].toInt())
        assertEquals(128, nv12[w * h].toInt() and 0xFF)
        assertEquals(128, nv12[w * h + 1].toInt() and 0xFF)
        assertEquals(126, i420[0].toInt())
        assertEquals(128, i420[w * h].toInt() and 0xFF)
        assertEquals(128, i420[w * h + w * h / 4].toInt() and 0xFF)
        val white = ByteArray(w * h * 3) { 255.toByte() }
        assertEquals(235, VideoLogic.rgbToNv12(white, w, h)[0].toInt() and 0xFF)
    }

    @Test
    fun 运镜确实产生帧间差且推近比静帧更可控() {
        val tl = VideoLogic.keyframeTimeline(2, 6, VideoLogic.CameraMotion.PUSH_IN)
        val w = 16; val h = 16
        val gradient = ByteArray(w * h * 3) { i ->
            val p = i / 3
            val x = p % w
            val y = p / w
            when (i % 3) { 0 -> (x * 15).toByte(); 1 -> (y * 15).toByte(); else -> 64.toByte() }
        }
        // 取中段运镜（首尾缓动阶段位移不足 1 像素，8bit 量化后与原帧相同）
        val a = VideoLogic.warpKeyframe(gradient, tl[4], tl[6], w, h, 0f)
        val b = VideoLogic.warpKeyframe(a, tl[6], tl[8], w, h, 0f)
        assertTrue(VideoLogic.meanAbsDiff(gradient, a) > 0f)
        assertTrue(VideoLogic.meanAbsDiff(a, b) > 0f)
        // 同一相机输出必须完全不变
        val same = VideoLogic.warpKeyframe(gradient, tl[4], tl[4], w, h, 0f)
        assertEquals(0f, VideoLogic.meanAbsDiff(gradient, same), 1e-4f)
        assertTrue(abs(VideoLogic.padRatio(VideoLogic.CameraMotion.PUSH_IN, 3)) < 1e-6f)
        assertTrue(VideoLogic.padRatio(VideoLogic.CameraMotion.PULL_OUT, 3) > 0f)
    }
}
