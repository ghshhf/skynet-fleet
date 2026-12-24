package app.skynet.tianwang.next

import android.graphics.Bitmap
import android.graphics.Canvas
import android.graphics.LinearGradient
import android.graphics.Paint
import android.graphics.Rect
import android.graphics.Shader
import android.graphics.Typeface
import kotlin.math.abs
import kotlin.math.max
import kotlin.math.min

/**
 * 成片排版：把出好的图排成成品海报。对齐服务端 poster_runner.py 的口径。
 *
 * PosterLogic 是纯逻辑（版式表/强调色/裁切尺寸），不碰 android.graphics，可 JVM 单测；
 * PosterEngine 是 Canvas 绘图，吃 Bitmap 吐 Bitmap，由 ImageScreen 调用并保存。
 * 全本地完成：不联网、不调模型，所以对任何后端出的图都成立。
 */
object PosterLogic {

    data class Layout(val w: Int, val h: Int, val imgH: Int, val full: Boolean)

    /** (画布宽, 画布高, 图区高, 是否全幅) —— 与 poster_runner.LAYOUTS 逐项一致。 */
    val LAYOUTS: Map<String, Layout> = mapOf(
        "poster" to Layout(1080, 1350, 900, false),
        "square" to Layout(1080, 1080, 780, false),
        "story" to Layout(1080, 1920, 1300, false),
        "full" to Layout(1080, 1350, 1350, true),
        "card" to Layout(1080, 1440, 1000, false),
        "wide" to Layout(1920, 1080, 1080, true)
    )

    fun layoutNames(): String = LAYOUTS.keys.sorted().joinToString(", ")

    data class Crop(val left: Int, val top: Int, val right: Int, val bottom: Int)

    /** cover 裁切：返回缩放后的 (宽,高)，中心裁切由调用方做。 */
    fun coverSize(srcW: Int, srcH: Int, dstW: Int, dstH: Int): Pair<Int, Int> {
        val srcAr = srcW.toDouble() / srcH
        val dstAr = dstW.toDouble() / dstH
        return if (srcAr > dstAr) {
            val nh = dstH
            (dstH * srcAr).toInt() to nh
        } else {
            val nw = dstW
            nw to (dstW / srcAr).toInt()
        }
    }

    /** 在源图坐标内取与目标同宽高比的最大居中矩形，供单次 drawBitmap 裁切缩放。 */
    fun coverCrop(srcW: Int, srcH: Int, dstW: Int, dstH: Int): Crop {
        val sw = srcW.coerceAtLeast(1)
        val sh = srcH.coerceAtLeast(1)
        val srcAr = sw.toDouble() / sh
        val dstAr = dstW.coerceAtLeast(1).toDouble() / dstH.coerceAtLeast(1)
        val (cw, ch) = if (srcAr > dstAr) {
            (sh * dstAr).toInt().coerceIn(1, sw) to sh
        } else {
            sw to (sw / dstAr).toInt().coerceIn(1, sh)
        }
        val left = (sw - cw) / 2
        val top = (sh - ch) / 2
        return Crop(left, top, left + cw, top + ch)
    }

    fun rgbToHls(r: Double, g: Double, b: Double): DoubleArray {
        val mx = maxOf(r, g, b)
        val mn = minOf(r, g, b)
        val l = (mx + mn) / 2.0
        var h = 0.0
        var s = 0.0
        if (mx != mn) {
            val d = mx - mn
            s = if (l > 0.5) d / (2.0 - mx - mn) else d / (mx + mn)
            h = when (mx) {
                r -> (g - b) / d + if (g < b) 6.0 else 0.0
                g -> (b - r) / d + 2.0
                else -> (r - g) / d + 4.0
            }
            h /= 6.0
        }
        return doubleArrayOf(h, l, s)
    }

    fun hlsToRgb(h: Double, l: Double, s: Double): IntArray {
        if (s == 0.0) {
            val v = (l * 255).toInt()
            return intArrayOf(v, v, v)
        }
        fun hue2rgb(p: Double, q: Double, t0: Double): Double {
            var t = t0
            if (t < 0.0) { t += 1.0 }
            if (t > 1.0) { t -= 1.0 }
            if (t < 1.0 / 6.0) return p + (q - p) * 6.0 * t
            if (t < 0.5) return q
            if (t < 2.0 / 3.0) return p + (q - p) * (2.0 / 3.0 - t) * 6.0
            return p
        }
        val q = if (l < 0.5) l * (1 + s) else l + s - l * s
        val p = 2 * l - q
        return intArrayOf(
            (hue2rgb(p, q, h + 1.0 / 3.0) * 255).toInt(),
            (hue2rgb(p, q, h) * 255).toInt(),
            (hue2rgb(p, q, h - 1.0 / 3.0) * 255).toInt()
        )
    }

    /** pixels 为 ARGB IntArray；返回强调色 ARGB。太灰返回不透明白。 */
    fun accent(pixels: IntArray): Int {
        var best = doubleArrayOf(1.0, 1.0, 1.0)
        var bestScore = -1.0
        for (argb in pixels) {
            val r = ((argb shr 16) and 0xFF) / 255.0
            val g = ((argb shr 8) and 0xFF) / 255.0
            val b = (argb and 0xFF) / 255.0
            val hls = rgbToHls(r, g, b)
            val l = hls[1]
            val s = hls[2]
            if (l < 0.18 || l > 0.9) continue
            val score = s * (1 - abs(l - 0.55))
            if (score > bestScore) {
                bestScore = score
                best = doubleArrayOf(r, g, b)
            }
        }
        if (bestScore < 0.08) return (0xFF shl 24) or 0xFFFFFF
        val hls = rgbToHls(best[0], best[1], best[2])
        val nl = min(0.72, max(0.55, hls[1]))
        val ns = min(1.0, hls[2] * 1.25)
        val rgb = hlsToRgb(hls[0], nl, ns)
        return (0xFF shl 24) or (rgb[0] shl 16) or (rgb[1] shl 8) or rgb[2]
    }
}

object PosterEngine {

    private fun paintOf(size: Float, bold: Boolean, color: Int): Paint =
        Paint(Paint.ANTI_ALIAS_FLAG).apply {
            textSize = size
            this.color = color
            typeface = if (bold) Typeface.DEFAULT_BOLD else Typeface.DEFAULT
        }

    private fun wrap(text: String, p: Paint, maxW: Float): List<String> {
        val out = mutableListOf<String>()
        var cur = ""
        for (ch in text) {
            if (ch == '\n') {
                out.add(cur)
                cur = ""
                continue
            }
            val t = cur + ch
            if (p.measureText(t) > maxW && cur.isNotEmpty()) {
                out.add(cur)
                cur = ch.toString()
            } else {
                cur = t
            }
        }
        if (cur.isNotEmpty()) out.add(cur)
        return out
    }

    fun build(
        src: Bitmap,
        title: String = "",
        sub: String = "",
        tag: String = "",
        footer: String = "",
        layout: String = "poster",
        dark: Boolean = true
    ): Result<Bitmap> = runCatching {
        val L = PosterLogic.LAYOUTS[layout]
            ?: error("未知版式「$layout」，可选：${PosterLogic.layoutNames()}")
        val W = L.w
        val H = L.h
        val imgH = L.imgH
        val full = L.full

        val canvas = Bitmap.createBitmap(W, H, Bitmap.Config.ARGB_8888)
        val c = Canvas(canvas)
        c.drawColor(if (dark) 0xFF0E0F12.toInt() else 0xFFFAF9F6.toInt())

        // 单次 drawBitmap 完成 cover 裁切与缩放，不再生成整幅中间 Bitmap。
        val crop = PosterLogic.coverCrop(src.width, src.height, W, imgH)
        c.drawBitmap(
            src,
            Rect(crop.left, crop.top, crop.right, crop.bottom),
            Rect(0, 0, W, imgH),
            Paint(Paint.FILTER_BITMAP_FLAG),
        )

        if (full) {
            val grad = LinearGradient(
                0f, H * 0.45f, 0f, H.toFloat(),
                0x0008090C.toInt(), 0xEB08090C.toInt(), Shader.TileMode.CLAMP
            )
            c.drawRect(0f, H * 0.45f, W.toFloat(), H.toFloat(), Paint().apply { shader = grad })
        }

        val small = Bitmap.createScaledBitmap(src, 64, 64, true)
        val px = IntArray(64 * 64)
        small.getPixels(px, 0, 64, 0, 0, 64, 64)
        small.recycle()
        val ac = PosterLogic.accent(px)
        val ink = if (dark) 0xFFF7F6F3.toInt() else 0xFF16161A.toInt()

        val margin = (W * 0.075).toInt()
        val inner = W - margin * 2
        val U = if (H >= W) W else (H * 0.8).toInt()

        if (!full) {
            c.drawRect(
                margin.toFloat(), (imgH - 4).toFloat(),
                (margin + (inner * 0.18).toInt()).toFloat(), imgH.toFloat(),
                Paint().apply { color = ac }
            )
        }

        var cy = if (!full) imgH + (H * 0.045).toInt()
        else (H * (if (W > H) 0.52 else 0.62)).toInt()

        if (tag.isNotBlank()) {
            val f = paintOf((U * 0.024).toFloat(), true, 0xFF0C0C0E.toInt())
            val upper = tag.uppercase()
            val tw = f.measureText(upper)
            val pad = (U * 0.014).toFloat()
            c.drawRect(
                margin.toFloat(), cy.toFloat(),
                margin + tw + pad * 2, cy + (U * 0.048).toFloat(),
                Paint().apply { color = ac }
            )
            c.drawText(upper, margin + pad, cy + (U * 0.007).toFloat(), f)
            cy += (U * 0.075).toInt()
        }

        if (title.isNotBlank()) {
            var chosen = paintOf(36f, true, ink)
            var lines = listOf<String>()
            for (s in listOf(96f, 84f, 72f, 64f, 56f, 48f, 42f, 36f)) {
                val pp = paintOf(s, true, ink)
                val ls = wrap(title, pp, inner.toFloat())
                if (ls.size <= 2 && ls.all { pp.measureText(it) <= inner }) {
                    chosen = pp
                    lines = ls
                    break
                }
            }
            if (lines.isEmpty()) {
                chosen = paintOf(36f, true, ink)
                lines = wrap(title, chosen, inner.toFloat()).take(2)
            }
            for (line in lines) {
                c.drawText(line, margin.toFloat(), cy.toFloat(), chosen)
                cy += (chosen.textSize * 1.28f).toInt()
            }
            cy += (H * 0.012).toInt()
        }

        if (sub.isNotBlank()) {
            val f = paintOf((U * 0.031).toFloat(), false, if (dark) ac else 0xFF46464E.toInt())
            for (line in wrap(sub, f, inner.toFloat())) {
                c.drawText(line, margin.toFloat(), cy.toFloat(), f)
                cy += (U * 0.045).toInt()
            }
        }

        val fp = paintOf(
            (U * 0.021).toFloat(), false,
            if (dark) 0xFF96969E.toInt() else 0xFF787880.toInt()
        )
        val fy = (H - H * 0.055).toFloat()
        val foot = footer.ifBlank { "SKYNET FLEET  ·  NPU ON PHONE" }
        c.drawText(foot, margin.toFloat(), fy, fp)
        val right = "${src.width}x${src.height} · QNN HTP"
        c.drawText(right, W - margin - fp.measureText(right), fy, fp)

        canvas
    }
}
