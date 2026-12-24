package app.skynet.tianwang.next

import android.graphics.Bitmap
import androidx.compose.foundation.Image
import androidx.compose.foundation.background
import androidx.compose.foundation.layout.Arrangement
import androidx.compose.foundation.layout.Box
import androidx.compose.foundation.layout.Column
import androidx.compose.foundation.layout.Row
import androidx.compose.foundation.layout.Spacer
import androidx.compose.foundation.layout.aspectRatio
import androidx.compose.foundation.layout.fillMaxSize
import androidx.compose.foundation.layout.fillMaxWidth
import androidx.compose.foundation.layout.height
import androidx.compose.foundation.layout.padding
import androidx.compose.foundation.layout.width
import androidx.compose.foundation.horizontalScroll
import androidx.compose.foundation.rememberScrollState
import androidx.compose.foundation.shape.RoundedCornerShape
import androidx.compose.foundation.verticalScroll
import androidx.compose.material3.Button
import androidx.compose.material3.HorizontalDivider
import androidx.compose.material3.MaterialTheme
import androidx.compose.material3.OutlinedTextField
import androidx.compose.material3.Text
import androidx.compose.material3.TextButton
import androidx.compose.runtime.Composable
import androidx.compose.runtime.LaunchedEffect
import androidx.compose.runtime.getValue
import androidx.compose.runtime.mutableStateOf
import androidx.compose.runtime.remember
import androidx.compose.runtime.rememberCoroutineScope
import androidx.compose.runtime.setValue
import androidx.compose.ui.Alignment
import androidx.compose.ui.Modifier
import androidx.compose.ui.draw.clip
import androidx.compose.ui.graphics.asImageBitmap
import androidx.compose.ui.layout.ContentScale
import androidx.compose.ui.platform.LocalContext
import androidx.compose.ui.text.font.FontWeight
import androidx.compose.ui.unit.dp
import androidx.compose.ui.unit.sp
import kotlinx.coroutines.Dispatchers
import kotlinx.coroutines.launch
import kotlinx.coroutines.withContext
import java.io.ByteArrayOutputStream

/**
 * 本机出图：提示词 → 手机自己跑 diffusion → 图片就在这一页。
 *
 * 引擎、模型、QNN 库全在这台手机里，界面上不给「去连谁」的入口。
 * 目录/端口/类型是可改的数据（换机、换模型位置都能在界面上改），不是代码常量。
 */
@Composable
fun ImageScreen(
    autoSelftest: Boolean = false,
    autoPrompt: String = "",
) {
    val ctx = LocalContext.current
    val scope = rememberCoroutineScope()
    var models by remember { mutableStateOf<List<ImageEngine.ImageModel>>(emptyList()) }
    var model by remember { mutableStateOf("") }
    var size by remember { mutableStateOf(512 to 512) }
    var prompt by remember { mutableStateOf("") }
    var negative by remember { mutableStateOf("") }
    var steps by remember { mutableStateOf("20") }
    var cfg by remember { mutableStateOf("7") }
    var seed by remember { mutableStateOf("-1") }
    var busy by remember { mutableStateOf(false) }
    var status by remember { mutableStateOf("") }
    var err by remember { mutableStateOf("") }
    var saved by remember { mutableStateOf("") }
    var bitmap by remember { mutableStateOf<androidx.compose.ui.graphics.ImageBitmap?>(null) }
    var lastBytes by remember { mutableStateOf<ByteArray?>(null) }
    var style by remember { mutableStateOf("") }
    var upBitmap by remember { mutableStateOf<androidx.compose.ui.graphics.ImageBitmap?>(null) }
    var upBytes by remember { mutableStateOf<ByteArray?>(null) }
    var upSize by remember { mutableStateOf("") }
    var upBusy by remember { mutableStateOf(false) }
    var posterBitmap by remember { mutableStateOf<androidx.compose.ui.graphics.ImageBitmap?>(null) }
    var posterBytes by remember { mutableStateOf<ByteArray?>(null) }
    var posterLayout by remember { mutableStateOf("poster") }
    var posterTitle by remember { mutableStateOf("") }
    var posterSub by remember { mutableStateOf("") }
    var posterTag by remember { mutableStateOf("") }
    var posterBusy by remember { mutableStateOf(false) }
    var posterSize by remember { mutableStateOf("") }
    var showCfg by remember { mutableStateOf(false) }
    var rootText by remember { mutableStateOf("") }
    var portText by remember { mutableStateOf("") }
    var engineType by remember { mutableStateOf("sd15npu") }

    fun scan() {
        models = ImageEngine.scan(ctx)
        if (model.isBlank() || models.none { it.name == model }) {
            model = models.firstOrNull()?.name ?: ""
        }
        val sizes = models.firstOrNull { it.name == model }?.sizes ?: listOf(512 to 512)
        if (size !in sizes) size = sizes.first()
        rootText = ImageEngine.root(ctx).absolutePath
        portText = ImageEngine.port(ctx).toString()
        engineType = ImageEngine.type(ctx)
    }

    fun generate(checkOnly: Boolean, promptOverride: String? = null) {
        if (busy) return
        if (models.isEmpty()) {
            err = "本机还没找到出图模型。确认引擎资源目录里有 models/<名字>/（SD 要 unet.bin，DiT 要 *.bin）。"
            android.util.Log.i("TianwangImage", "自检失败：本机模型 0 个 · ${ImageEngine.root(ctx)}")
            return
        }
        val p = (promptOverride ?: prompt).trim()
        if (!checkOnly && p.isBlank()) {
            err = "先写一句提示词"
            return
        }
        busy = true
        err = ""
        saved = ""
        upBitmap = null
        upBytes = null
        upSize = ""
        status = "正在启动本机引擎（首次要加载约 1.2G 权重，20~30 秒）…"
        scope.launch {
            val started = ImageEngine.ensureStarted(ctx, model, size.first, size.second)
            if (started.isFailure) {
                err = "引擎没起来：${started.exceptionOrNull()?.message}\n${ImageEngine.lastLog().takeLast(300)}"
                android.util.Log.i("TianwangImage", "引擎启动失败 ${err.take(300)}")
                status = ""
                busy = false
                return@launch
            }
            android.util.Log.i("TianwangImage", "引擎就绪 ${ImageEngine.status(ctx)}")
            if (checkOnly) {
                status = "引擎自检通过 · ${ImageEngine.status(ctx)}"
                busy = false
                return@launch
            }
            status = "正在出图…"
            val r = ImageEngine.generate(
                ctx = ctx,
                prompt = p,
                negative = negative.trim(),
                w = size.first, h = size.second,
                steps = steps.toIntOrNull() ?: 20,
                cfg = cfg.toFloatOrNull() ?: 7f,
                seed = seed.toLongOrNull() ?: -1,
                style = style.ifBlank { null },
            ) { status = it }
            r.onSuccess { bytes ->
                lastBytes = bytes
                bitmap = withContext(Dispatchers.IO) { ImageEngine.decode(bytes) }
                status = if (bitmap == null) "引擎回了数据，但解不出图片" else
                    "出好了 · ${bytes.size / 1024} KB · ${size.first}×${size.second}"
                android.util.Log.i("TianwangImage", "出图成功 ${bytes.size} 字节 · ${status}")
            }.onFailure { e ->
                err = "出图失败：${e.message}"
                android.util.Log.i("TianwangImage", "出图失败 ${err.take(300)}")
                status = ""
            }
            busy = false
        }
    }

    fun upscale() {
        val src = lastBytes ?: return
        if (upBusy) return
        upBusy = true
        err = ""
        status = "正在拉起 NPU 放大服务…"
        scope.launch {
            ImageEngine.upscale(ctx, src, size.first, size.second) { status = it }
                .onSuccess { (bytes, dims) ->
                    upBytes = bytes
                    upBitmap = withContext(Dispatchers.IO) { ImageEngine.decode(bytes) }
                    upSize = "${dims.first}×${dims.second}"
                    status = "放大好了 · ${dims.first}×${dims.second} · ${bytes.size / 1024} KB"
                    android.util.Log.i("TianwangImage", "放大成功 ${dims.first}×${dims.second} ${bytes.size} 字节")
                }
                .onFailure { e ->
                    err = "放大失败：${e.message}"
                    status = ""
                    android.util.Log.i("TianwangImage", "放大失败 ${err.take(300)}")
                }
            upBusy = false
        }
    }

    fun poster() {
        val srcBytes = upBytes ?: lastBytes ?: return
        if (posterBusy) return
        posterBusy = true
        err = ""
        saved = ""
        scope.launch {
            val r = runCatching {
                withContext(Dispatchers.IO) {
                    val lay = PosterLogic.LAYOUTS[posterLayout]
                        ?: error("未知版式「$posterLayout」，可选：${PosterLogic.layoutNames()}")
                    val src = ImageEngine.decodeBitmap(srcBytes, maxOf(lay.w, lay.imgH))
                        ?: error("底图解不出来")
                    try {
                        val bmp = PosterEngine.build(
                            src,
                            title = posterTitle.trim(),
                            sub = posterSub.trim(),
                            tag = posterTag.trim(),
                            layout = posterLayout,
                        ).getOrThrow()
                        val bytes = ByteArrayOutputStream().use { s ->
                            bmp.compress(Bitmap.CompressFormat.PNG, 100, s)
                            s.toByteArray()
                        }
                        Triple(bmp.asImageBitmap(), bytes, "${bmp.width}×${bmp.height}")
                    } finally {
                        src.recycle()
                    }
                }
            }
            r.onSuccess { (img, bytes, sizeText) ->
                posterBytes = bytes
                posterBitmap = img
                posterSize = sizeText
                status = "成片好了 · $posterSize · ${bytes.size / 1024} KB（$posterLayout）"
                android.util.Log.i("TianwangImage", "成片成功 $posterSize ${bytes.size} 字节")
            }.onFailure { e ->
                err = "排版失败：${e.message}"
                status = ""
                android.util.Log.i("TianwangImage", "排版失败 ${err.take(300)}")
            }
            posterBusy = false
        }
    }

    // intent 自检：不用点屏（HyperOS 拦 adb input），一条命令就能验引擎/出图。
    // scan() 和自检必须在同一个 effect 里：分开的话第二个 effect 读到的还是
    // 首帧那个空的 models，会误报「本机模型 0 个」。
    LaunchedEffect(Unit) {
        scan()
        if (autoSelftest) generate(true)
        else if (autoPrompt.isNotBlank()) {
            prompt = autoPrompt
            generate(false, autoPrompt)
        }
    }

    Column(
        Modifier.fillMaxSize().verticalScroll(rememberScrollState())
            .padding(horizontal = 16.dp, vertical = 12.dp),
        verticalArrangement = Arrangement.spacedBy(10.dp),
    ) {
        Text("本机出图", fontSize = 18.sp, fontWeight = FontWeight.SemiBold,
            color = MaterialTheme.colorScheme.onSurface)
        Text(
            "引擎与模型都在这台手机里 · ${models.size} 个底模 · " +
                if (ImageEngine.hasRuntime(ctx)) "QNN 库已就位" else "QNN 库未找到",
            fontSize = 11.sp, color = MaterialTheme.colorScheme.onSurfaceVariant,
        )

        OutlinedTextField(
            prompt, { prompt = it },
            modifier = Modifier.fillMaxWidth(), minLines = 2,
            label = { Text("画面提示词") },
            placeholder = { Text("a lighthouse at dawn, cinematic lighting") },
        )
        OutlinedTextField(
            negative, { negative = it },
            modifier = Modifier.fillMaxWidth(), singleLine = true,
            label = { Text("不想要什么（可留空）") },
            placeholder = { Text("blurry, lowres, watermark") },
        )

        Row(verticalAlignment = Alignment.CenterVertically) {
            Text("风格", fontSize = 12.sp, color = MaterialTheme.colorScheme.onSurfaceVariant)
            Spacer(Modifier.width(8.dp))
            Row(Modifier.weight(1f).horizontalScroll(rememberScrollState())) {
                val choices = listOf("" to "原图") + ImageEngineLogic.STYLES.map { it.key to it.value.doc }
                choices.forEach { (key, label) ->
                    TextButton(
                        onClick = { style = key },
                        enabled = !busy,
                        modifier = Modifier.padding(horizontal = 1.dp),
                    ) {
                        Text(label, fontSize = 10.5.sp,
                            color = if (key == style) MaterialTheme.colorScheme.primary
                            else MaterialTheme.colorScheme.onSurfaceVariant)
                    }
                }
            }
        }

        if (models.isNotEmpty()) {
            Row(verticalAlignment = Alignment.CenterVertically) {
                Text("底模", fontSize = 12.sp, color = MaterialTheme.colorScheme.onSurfaceVariant)
                Spacer(Modifier.width(8.dp))
                Row(Modifier.weight(1f)) {
                    models.forEach { m ->
                        TextButton(
                            onClick = {
                                model = m.name
                                if (size !in m.sizes) size = m.sizes.first()
                            },
                            enabled = !busy,
                        ) {
                            Text(m.name.take(14), fontSize = 11.sp,
                                color = if (m.name == model) MaterialTheme.colorScheme.primary
                                else MaterialTheme.colorScheme.onSurfaceVariant)
                        }
                    }
                }
            }
            val sizes = models.firstOrNull { it.name == model }?.sizes ?: listOf(512 to 512)
            Row(verticalAlignment = Alignment.CenterVertically) {
                Text("尺寸", fontSize = 12.sp, color = MaterialTheme.colorScheme.onSurfaceVariant)
                Spacer(Modifier.width(8.dp))
                sizes.take(7).forEach { s ->
                    TextButton(onClick = { size = s }, enabled = !busy) {
                        Text("${s.first}×${s.second}", fontSize = 11.sp,
                            color = if (s == size) MaterialTheme.colorScheme.primary
                            else MaterialTheme.colorScheme.onSurfaceVariant)
                    }
                }
            }
        } else {
            Text("本机模型目录：${ImageEngine.root(ctx).absolutePath}/models",
                fontSize = 10.5.sp, color = MaterialTheme.colorScheme.onSurfaceVariant)
        }

        Row(verticalAlignment = Alignment.CenterVertically) {
            OutlinedTextField(steps, { steps = it }, Modifier.weight(1f), singleLine = true,
                label = { Text("步数") })
            Spacer(Modifier.width(8.dp))
            OutlinedTextField(cfg, { cfg = it }, Modifier.weight(1f), singleLine = true,
                label = { Text("CFG") })
            Spacer(Modifier.width(8.dp))
            OutlinedTextField(seed, { seed = it }, Modifier.weight(1f), singleLine = true,
                label = { Text("种子 -1 随机") })
        }

        Row(verticalAlignment = Alignment.CenterVertically) {
            Button(onClick = { generate(false) }, enabled = !busy && models.isNotEmpty()) {
                Text(if (busy) "处理中…" else "出图", fontSize = 13.sp)
            }
            Spacer(Modifier.width(8.dp))
            TextButton(onClick = { generate(true) }, enabled = !busy && models.isNotEmpty()) {
                Text("引擎自检", fontSize = 12.sp)
            }
            Spacer(Modifier.weight(1f))
            TextButton(onClick = { showCfg = !showCfg }) { Text("引擎设置", fontSize = 12.sp) }
        }

        if (showCfg) {
            HorizontalDivider()
            Text("资源目录 / 端口 / 引擎类型（可改，改完重新自检）",
                fontSize = 11.sp, color = MaterialTheme.colorScheme.onSurfaceVariant)
            OutlinedTextField(rootText, { rootText = it }, Modifier.fillMaxWidth(), singleLine = true,
                label = { Text("引擎资源目录") })
            Row(verticalAlignment = Alignment.CenterVertically) {
                OutlinedTextField(portText, { portText = it }, Modifier.weight(1f), singleLine = true,
                    label = { Text("端口") })
                Spacer(Modifier.width(8.dp))
                Button(onClick = {
                    ImageEngine.setRoot(ctx, rootText)
                    portText.toIntOrNull()?.let { ImageEngine.setPort(ctx, it) }
                    ImageEngine.setType(ctx, engineType)
                    scan()
                    status = "已保存 · ${ImageEngineLogic.execFor(engineType)} · 点「引擎自检」确认"
                }) { Text("保存", fontSize = 12.sp) }
            }
            // SD 系 5 种 + DiT 系 4 种，与服务端 engine.py 的九种 type 对齐。
            Text("SD 引擎", fontSize = 11.sp, color = MaterialTheme.colorScheme.onSurfaceVariant)
            Row(Modifier.fillMaxWidth().horizontalScroll(rememberScrollState())) {
                ImageEngineLogic.SD_TYPES.forEach { t ->
                    TextButton(onClick = { engineType = t }, enabled = !busy) {
                        Text(t, fontSize = 11.sp,
                            color = if (t == engineType) MaterialTheme.colorScheme.primary
                            else MaterialTheme.colorScheme.onSurfaceVariant)
                    }
                }
            }
            Text("DiT 引擎（需对应模型）", fontSize = 11.sp,
                color = MaterialTheme.colorScheme.onSurfaceVariant)
            Row(Modifier.fillMaxWidth().horizontalScroll(rememberScrollState())) {
                ImageEngineLogic.DIT_TYPES.forEach { t ->
                    TextButton(onClick = { engineType = t }, enabled = !busy) {
                        Text(t, fontSize = 11.sp,
                            color = if (t == engineType) MaterialTheme.colorScheme.primary
                            else MaterialTheme.colorScheme.onSurfaceVariant)
                    }
                }
            }
            Text("当前：${ImageEngine.status(ctx)}", fontSize = 10.5.sp,
                color = MaterialTheme.colorScheme.onSurfaceVariant)
        }

        if (status.isNotBlank()) {
            Box(Modifier.fillMaxWidth().clip(RoundedCornerShape(8.dp))
                .background(MaterialTheme.colorScheme.surfaceVariant).padding(10.dp)) {
                Text(status, fontSize = 11.5.sp,
                    color = MaterialTheme.colorScheme.onSurfaceVariant)
            }
        }
        if (err.isNotBlank()) {
            Text(err, fontSize = 11.sp, color = MaterialTheme.colorScheme.error)
        }

        bitmap?.let { bmp ->
            Image(
                bmp, "生成的图片",
                Modifier.fillMaxWidth().aspectRatio(size.first.toFloat() / size.second.toFloat())
                    .clip(RoundedCornerShape(10.dp)),
                contentScale = ContentScale.Fit,
            )
            Row(verticalAlignment = Alignment.CenterVertically) {
                TextButton(onClick = {
                    lastBytes?.let { bytes ->
                        ImageEngine.save(ctx, bytes).onSuccess { saved = "已保存到 $it" }
                            .onFailure { err = "保存失败：${it.message}" }
                    }
                }) { Text("保存到相册", fontSize = 12.sp) }
                TextButton(onClick = { upscale() }, enabled = !upBusy && !busy &&
                    ImageEngine.upscalers(ctx).isNotEmpty()) {
                    Text(if (upBusy) "放大中…" else "4× 放大", fontSize = 12.sp)
                }
                TextButton(onClick = {
                    bitmap = null; lastBytes = null; saved = ""
                    upBitmap = null; upBytes = null; upSize = ""
                    posterBitmap = null; posterBytes = null; posterSize = ""
                    ImageEngine.stopUpscaler()
                }) { Text("清掉", fontSize = 12.sp) }
            }
            if (ImageEngine.upscalers(ctx).isEmpty()) {
                Text("没装放大权重，4× 放大不可用（models/upscaler_*/upscaler.bin）",
                    fontSize = 10.5.sp, color = MaterialTheme.colorScheme.onSurfaceVariant)
            }
        }
        upBitmap?.let { bmp ->
            Text(if (upSize.isNotBlank()) "放大结果 · $upSize" else "放大结果",
                fontSize = 12.sp, color = MaterialTheme.colorScheme.onSurfaceVariant)
            Image(
                bmp, "放大后的图片",
                Modifier.fillMaxWidth().clip(RoundedCornerShape(10.dp)),
                contentScale = ContentScale.Fit,
            )
            TextButton(onClick = {
                upBytes?.let { bytes ->
                    ImageEngine.save(ctx, bytes).onSuccess { saved = "放大图已保存到 $it" }
                        .onFailure { err = "保存失败：${it.message}" }
                }
            }) { Text("保存放大图", fontSize = 12.sp) }
        }
        HorizontalDivider(Modifier.padding(vertical = 8.dp))
        Text("成片排版", fontSize = 13.sp, fontWeight = FontWeight.Medium)
        Text("把出图/放大结果排成成品海报，全本机完成", fontSize = 11.sp,
            color = MaterialTheme.colorScheme.onSurfaceVariant)
        Row(Modifier.horizontalScroll(rememberScrollState())) {
            PosterLogic.LAYOUTS.keys.sorted().forEach { lay ->
                TextButton(onClick = { posterLayout = lay },
                    enabled = !posterBusy) {
                    Text(if (lay == posterLayout) "[$lay]" else lay, fontSize = 12.sp)
                }
            }
        }
        OutlinedTextField(posterTitle, { posterTitle = it },
            modifier = Modifier.fillMaxWidth(), singleLine = true,
            label = { Text("标题（可留空）") })
        OutlinedTextField(posterSub, { posterSub = it },
            modifier = Modifier.fillMaxWidth(), singleLine = true,
            label = { Text("副标题（可留空）") })
        OutlinedTextField(posterTag, { posterTag = it },
            modifier = Modifier.fillMaxWidth(), singleLine = true,
            label = { Text("角标（可留空）") })
        TextButton(
            onClick = { poster() },
            enabled = !posterBusy && !busy && (lastBytes != null || upBytes != null),
        ) {
            Text(if (posterBusy) "排版中…" else "生成成片（$posterLayout）", fontSize = 12.sp)
        }
        posterBitmap?.let { bmp ->
            Text(if (posterSize.isNotBlank()) "成片 · $posterSize" else "成片",
                fontSize = 12.sp, color = MaterialTheme.colorScheme.onSurfaceVariant)
            Image(
                bmp, "成片海报",
                Modifier.fillMaxWidth().clip(RoundedCornerShape(10.dp)),
                contentScale = ContentScale.Fit,
            )
            TextButton(onClick = {
                posterBytes?.let { bytes ->
                    ImageEngine.save(ctx, bytes).onSuccess { saved = "成片已保存到 $it" }
                        .onFailure { err = "保存失败：${it.message}" }
                }
            }) { Text("保存成片", fontSize = 12.sp) }
        }
        if (saved.isNotBlank()) Text(saved, fontSize = 11.sp,
            color = MaterialTheme.colorScheme.onSurfaceVariant)
        Spacer(Modifier.height(20.dp))
    }
}
