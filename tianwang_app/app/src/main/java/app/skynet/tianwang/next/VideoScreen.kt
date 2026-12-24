package app.skynet.tianwang.next

import android.content.Context
import android.provider.MediaStore
import androidx.compose.foundation.background
import androidx.compose.foundation.layout.Arrangement
import androidx.compose.foundation.layout.Box
import androidx.compose.foundation.layout.Column
import androidx.compose.foundation.layout.Row
import androidx.compose.foundation.layout.Spacer
import androidx.compose.foundation.layout.fillMaxSize
import androidx.compose.foundation.layout.fillMaxWidth
import androidx.compose.foundation.layout.height
import androidx.compose.foundation.layout.padding
import androidx.compose.foundation.layout.width
import androidx.compose.foundation.rememberScrollState
import androidx.compose.foundation.shape.RoundedCornerShape
import androidx.compose.foundation.verticalScroll
import androidx.compose.material3.Button
import androidx.compose.material3.DropdownMenu
import androidx.compose.material3.DropdownMenuItem
import androidx.compose.material3.ExperimentalMaterial3Api
import androidx.compose.material3.ExposedDropdownMenuBox
import androidx.compose.material3.ExposedDropdownMenuDefaults
import androidx.compose.material3.HorizontalDivider
import androidx.compose.material3.LinearProgressIndicator
import androidx.compose.material3.MaterialTheme
import androidx.compose.material3.OutlinedTextField
import androidx.compose.material3.Text
import androidx.compose.material3.TextButton
import androidx.compose.runtime.Composable
import androidx.compose.runtime.LaunchedEffect
import androidx.compose.runtime.getValue
import androidx.compose.runtime.key
import androidx.compose.runtime.mutableStateOf
import androidx.compose.runtime.remember
import androidx.compose.runtime.rememberCoroutineScope
import androidx.compose.runtime.setValue
import androidx.compose.ui.Alignment
import androidx.compose.ui.Modifier
import androidx.compose.ui.draw.clip
import androidx.compose.ui.platform.LocalContext
import androidx.compose.ui.text.font.FontWeight
import androidx.compose.ui.unit.dp
import androidx.compose.ui.unit.sp
import kotlinx.coroutines.launch

private val VIDEO_SIZES: List<Pair<Int, Int>> = VideoLogic.SUPPORTED_SIZES
    .sortedWith(compareBy({ it.first }, { it.second }))

private val VIDEO_MOTION_LABELS: Map<VideoLogic.CameraMotion, String> = mapOf(
    VideoLogic.CameraMotion.PUSH_IN to "推进",
    VideoLogic.CameraMotion.PULL_OUT to "拉远",
    VideoLogic.CameraMotion.PAN_LEFT to "左移",
    VideoLogic.CameraMotion.PAN_RIGHT to "右移",
    VideoLogic.CameraMotion.TILT_UP to "上摇",
    VideoLogic.CameraMotion.TILT_DOWN to "下摇",
    VideoLogic.CameraMotion.ORBIT to "环绕",
)

/**
 * 端侧视频生成：提示词 → 本机逐张出稀疏关键帧 → 几何运镜与交叉淡化 → 本机编码 mp4。
 *
 * 与「本机出图」共用同一套模型和 QNN HTP 独占闸门；没有可用后端 / 模型 / patch 时
 * 直接禁用生成并说清缺什么，绝不退化为黑底占位片。
 */
@OptIn(ExperimentalMaterial3Api::class)
@Composable
fun VideoScreen(autoPrompt: String = "") {
    val ctx = LocalContext.current
    val scope = rememberCoroutineScope()

    var probe by remember { mutableStateOf<BackendProbeResult?>(null) }
    var models by remember { mutableStateOf<List<ImageEngine.ImageModel>>(emptyList()) }
    var model by remember { mutableStateOf("") }
    var size by remember { mutableStateOf(512 to 512) }
    var motion by remember { mutableStateOf(VideoLogic.CameraMotion.PUSH_IN) }

    var prompt by remember { mutableStateOf("") }
    var negative by remember { mutableStateOf("") }
    var duration by remember { mutableStateOf("3") }
    var playFps by remember { mutableStateOf("24") }
    var genFps by remember { mutableStateOf("6") }
    var steps by remember { mutableStateOf("12") }
    var seed by remember { mutableStateOf("-1") }
    var denoise by remember { mutableStateOf("0.28") }

    var busy by remember { mutableStateOf(false) }
    var progress by remember { mutableStateOf<VideoEngine.VideoProgress?>(null) }
    var status by remember { mutableStateOf("") }
    var err by remember { mutableStateOf("") }
    var savedTip by remember { mutableStateOf("") }
    var result by remember { mutableStateOf<VideoEngine.VideoResult?>(null) }
    var showBackendDetail by remember { mutableStateOf(false) }

    fun refresh(force: Boolean = false) {
        probe = VideoBackendProbe.probe(ctx, force = force)
        models = ImageEngine.scan(ctx)
        if (model.isBlank() || models.none { it.name == model }) {
            model = models.firstOrNull()?.name ?: ""
        }
    }

    fun start() {
        if (busy) return
        val currentModel = models.firstOrNull { it.name == model }
        val cap = probe?.preferred
        if (cap == null || !cap.ready || cap.kind != DiffusionBackendKind.QNN_HTP) return
        if (currentModel == null) return
        if (prompt.trim().isBlank()) return

        busy = true
        err = ""
        status = ""
        savedTip = ""
        result = null
        progress = VideoEngine.VideoProgress(
            stage = "准备中", current = 0, total = 1,
            message = "正在启动本机引擎（首次加载权重需要一点时间）…",
        )
        val req = VideoEngine.VideoRequest(
            prompt = prompt.trim(),
            negative = negative.trim(),
            durationSec = duration.toIntOrNull()?.coerceIn(1, 10) ?: 3,
            playFps = playFps.toIntOrNull()?.coerceIn(1, 60) ?: 24,
            genFps = genFps.toIntOrNull()?.coerceIn(1, 60) ?: 6,
            size = size,
            motion = motion,
            steps = steps.toIntOrNull()?.coerceIn(1, 50) ?: 12,
            seed = seed.toLongOrNull() ?: -1,
            denoise = denoise.toFloatOrNull()?.coerceIn(0f, 1f) ?: 0.28f,
            model = model,
        )
        scope.launch {
            val r = VideoEngine.generate(ctx, req) { p -> progress = p }
            r.onSuccess { res ->
                result = res
                status = "生成完成 · ${res.durationSec} 秒 · ${res.frames} 帧 · ${res.keyframes} 个关键帧"
                savedTip = "成片已由引擎写入系统相册，无需重复保存"
            }.onFailure { e ->
                err = "生成失败：${e.message ?: VideoEngine.lastError}"
                status = ""
            }
            progress = null
            busy = false
        }
    }

    LaunchedEffect(Unit) {
        refresh()
        if (autoPrompt.isNotBlank()) {
            prompt = autoPrompt
            start()
        }
    }

    val preferred = probe?.preferred
    val displayBackend = preferred
        ?: probe?.candidates?.firstOrNull { it.kind == DiffusionBackendKind.UNAVAILABLE }
    val backendOk = preferred?.ready == true && preferred.kind == DiffusionBackendKind.QNN_HTP
    val currentModel = models.firstOrNull { it.name == model }
    val patchOk = currentModel == null || size == (512 to 512) ||
        ImageEngineLogic.patchFor(currentModel.dir, size.first, size.second) != null

    val blockers = buildList {
        if (probe == null) add("正在探测本机扩散后端，请稍候")
        else if (!backendOk) {
            val reason = displayBackend?.reason ?: "本机没有可用的扩散后端"
            add(if (preferred?.ready == true)
                "当前就绪后端是 ${preferred.label}，但端侧视频帧链只接入 QNN HTP（$reason）"
            else "无可用扩散后端：$reason")
        }
        if (models.isEmpty()) add("本机没有扩散模型权重，请先在「本机出图」下载模型")
        if (currentModel != null) {
            if (!ImageEngine.hasRuntime(ctx)) add("QNN HTP 运行库未安装，无法跑扩散帧链")
            if (!patchOk) add("所选模型缺少 ${size.first}×${size.second} 的 patch，请换分辨率或换模型")
        }
        if (prompt.trim().isBlank()) add("先写一句提示词")
    }
    val canGenerate = !busy && blockers.isEmpty()

    Column(
        Modifier.fillMaxSize().verticalScroll(rememberScrollState())
            .padding(horizontal = 16.dp, vertical = 12.dp),
        verticalArrangement = Arrangement.spacedBy(10.dp),
    ) {
        Text("端侧视频生成 · 本机算力", fontSize = 18.sp, fontWeight = FontWeight.SemiBold,
            color = MaterialTheme.colorScheme.onSurface)
        Box(
            Modifier.fillMaxWidth().clip(RoundedCornerShape(8.dp))
                .background(MaterialTheme.colorScheme.surfaceVariant).padding(10.dp),
        ) {
            Column(verticalArrangement = Arrangement.spacedBy(3.dp)) {
                Text("当前后端：${displayBackend?.label ?: "探测中…"}",
                    fontSize = 12.sp, fontWeight = FontWeight.Medium,
                    color = if (backendOk) MaterialTheme.colorScheme.primary
                    else MaterialTheme.colorScheme.onSurface)
                Text(displayBackend?.reason ?: "正在读取本机运行库能力…",
                    fontSize = 10.5.sp, lineHeight = 15.sp,
                    color = MaterialTheme.colorScheme.onSurfaceVariant)
                TextButton(onClick = { showBackendDetail = !showBackendDetail },
                    modifier = Modifier.padding(0.dp)) {
                    Text(if (showBackendDetail) "收起后端明细" else "查看后端明细", fontSize = 11.sp)
                }
                if (showBackendDetail) {
                    probe?.candidates?.forEach { c ->
                        Text("${c.label} · ${if (c.ready) "就绪" else "不可用"}：${c.reason}",
                            fontSize = 10.sp, lineHeight = 14.sp,
                            color = MaterialTheme.colorScheme.onSurfaceVariant)
                    }
                }
            }
        }

        if (models.isNotEmpty()) {
            LabeledDropdown(
                label = "模型",
                valueText = model,
                options = models.map { it.name },
                optionText = { it },
                enabled = !busy,
                onSelect = { model = it },
            )
        } else {
            Text("本机没有扩散模型权重，请先在「本机出图」下载模型。",
                fontSize = 11.sp, color = MaterialTheme.colorScheme.error)
        }

        Row(verticalAlignment = Alignment.CenterVertically) {
            LabeledDropdown(
                label = "分辨率",
                valueText = "${size.first}×${size.second}",
                options = VIDEO_SIZES,
                optionText = { "${it.first}×${it.second}" },
                enabled = !busy,
                onSelect = { size = it },
                modifier = Modifier.weight(1f),
            )
            Spacer(Modifier.width(8.dp))
            LabeledDropdown(
                label = "运镜",
                valueText = VIDEO_MOTION_LABELS[motion] ?: "推进",
                options = VideoLogic.CameraMotion.entries.toList(),
                optionText = { VIDEO_MOTION_LABELS[it] ?: it.name },
                enabled = !busy,
                onSelect = { motion = it },
                modifier = Modifier.weight(1f),
            )
        }

        OutlinedTextField(
            prompt, { prompt = it },
            modifier = Modifier.fillMaxWidth(), minLines = 2,
            label = { Text("画面提示词") },
            placeholder = { Text("清晨海边的灯塔，电影感光线") },
        )
        OutlinedTextField(
            negative, { negative = it },
            modifier = Modifier.fillMaxWidth(), singleLine = true,
            label = { Text("不想要什么（可留空）") },
            placeholder = { Text("模糊、低清、水印、文字") },
        )

        Row(verticalAlignment = Alignment.CenterVertically) {
            OutlinedTextField(duration, { duration = it }, Modifier.weight(1f), singleLine = true,
                label = { Text("时长（秒）") })
            Spacer(Modifier.width(8.dp))
            OutlinedTextField(genFps, { genFps = it }, Modifier.weight(1f), singleLine = true,
                label = { Text("生成帧率") })
        }
        Row(verticalAlignment = Alignment.CenterVertically) {
            OutlinedTextField(playFps, { playFps = it }, Modifier.weight(1f), singleLine = true,
                label = { Text("播放帧率") })
            Spacer(Modifier.width(8.dp))
            OutlinedTextField(steps, { steps = it }, Modifier.weight(1f), singleLine = true,
                label = { Text("步数") })
        }
        Row(verticalAlignment = Alignment.CenterVertically) {
            OutlinedTextField(seed, { seed = it }, Modifier.weight(1f), singleLine = true,
                label = { Text("种子 -1 随机") })
            Spacer(Modifier.width(8.dp))
            OutlinedTextField(denoise, { denoise = it }, Modifier.weight(1f), singleLine = true,
                label = { Text("去噪强度") })
        }

        Row(verticalAlignment = Alignment.CenterVertically) {
            Button(onClick = { start() }, enabled = canGenerate) {
                Text(if (busy) "生成中…" else "开始生成", fontSize = 13.sp)
            }
            Spacer(Modifier.width(8.dp))
            TextButton(onClick = { VideoEngine.cancel(); status = "已请求取消…" },
                enabled = busy) {
                Text("取消", fontSize = 12.sp)
            }
            Spacer(Modifier.weight(1f))
            TextButton(onClick = {
                refresh(force = true)
                status = "已重新探测后端"
            }, enabled = !busy) {
                Text("强制重探", fontSize = 12.sp)
            }
        }

        if (blockers.isNotEmpty() && !busy) {
            Box(Modifier.fillMaxWidth().clip(RoundedCornerShape(8.dp))
                .background(MaterialTheme.colorScheme.surfaceVariant).padding(10.dp)) {
                Text("暂不能生成：${blockers.joinToString("；")}",
                    fontSize = 11.sp, lineHeight = 16.sp,
                    color = MaterialTheme.colorScheme.onSurfaceVariant)
            }
        }

        progress?.let { p ->
            val frac = if (p.total > 0) (p.current.toFloat() / p.total).coerceIn(0f, 1f) else 0f
            Text("${p.stage} · ${p.message}", fontSize = 11.5.sp,
                color = MaterialTheme.colorScheme.onSurfaceVariant)
            LinearProgressIndicator(progress = { frac },
                Modifier.fillMaxWidth().height(4.dp))
        }
        if (status.isNotBlank()) {
            Text(status, fontSize = 11.5.sp,
                color = MaterialTheme.colorScheme.onSurfaceVariant)
        }
        if (err.isNotBlank()) {
            Text(err, fontSize = 11.sp, color = MaterialTheme.colorScheme.error)
        }

        result?.let { res ->
            HorizontalDivider(Modifier.padding(vertical = 6.dp))
            Text("成片预览", fontSize = 13.sp, fontWeight = FontWeight.Medium)
            key(res.path) {
                VideoInline(playableVideoUri(ctx, res.path))
            }
            Text("${res.durationSec} 秒 · ${res.frames} 帧 · ${res.keyframes} 个关键帧",
                fontSize = 11.sp, color = MaterialTheme.colorScheme.onSurfaceVariant)
            Row(verticalAlignment = Alignment.CenterVertically) {
                TextButton(onClick = {
                    savedTip = "成片已由引擎写入系统相册：${res.path}（无需重复保存）"
                }) { Text("保存到相册", fontSize = 12.sp) }
                TextButton(onClick = { start() }, enabled = canGenerate) {
                    Text("重新生成", fontSize = 12.sp)
                }
                TextButton(onClick = { result = null; savedTip = "" }) {
                    Text("清掉", fontSize = 12.sp)
                }
            }
            if (savedTip.isNotBlank()) {
                Text(savedTip, fontSize = 11.sp,
                    color = MaterialTheme.colorScheme.onSurfaceVariant)
            }
        }
        Spacer(Modifier.height(20.dp))
    }
}

/**
 * 引擎写 MediaStore 成功时返回的是可读的相册展示路径，ExoPlayer 需要真正的媒体 URI；
 * 按文件名回查同一条记录即可播放。已是绝对路径或 content:// 时原样返回。
 */
private fun playableVideoUri(ctx: Context, path: String): String {
    if (path.startsWith("/") || path.startsWith("content://") || path.startsWith("file://")) return path
    val name = path.substringAfterLast('/')
    if (name.isBlank()) return path
    return runCatching {
        ctx.contentResolver.query(
            MediaStore.Video.Media.EXTERNAL_CONTENT_URI,
            arrayOf(MediaStore.Video.Media._ID),
            "${MediaStore.Video.Media.DISPLAY_NAME}=?", arrayOf(name), null,
        )?.use { c ->
            if (c.moveToFirst()) MediaStore.Video.Media.EXTERNAL_CONTENT_URI.buildUpon()
                .appendPath(c.getLong(0).toString()).build().toString()
            else path
        } ?: path
    }.getOrDefault(path)
}

@OptIn(ExperimentalMaterial3Api::class)
@Composable
private fun <T> LabeledDropdown(
    label: String,
    valueText: String,
    options: List<T>,
    optionText: (T) -> String,
    enabled: Boolean,
    onSelect: (T) -> Unit,
    modifier: Modifier = Modifier,
) {
    var expanded by remember { mutableStateOf(false) }
    ExposedDropdownMenuBox(
        expanded = expanded,
        onExpandedChange = { if (enabled) expanded = it },
        modifier = modifier,
    ) {
        OutlinedTextField(
            value = valueText,
            onValueChange = {},
            modifier = Modifier.fillMaxWidth().menuAnchor(),
            readOnly = true,
            enabled = enabled,
            singleLine = true,
            label = { Text(label) },
            trailingIcon = { ExposedDropdownMenuDefaults.TrailingIcon(expanded = expanded) },
        )
        DropdownMenu(expanded = expanded, onDismissRequest = { expanded = false }) {
            options.forEach { opt ->
                DropdownMenuItem(
                    text = { Text(optionText(opt), fontSize = 12.sp) },
                    onClick = { onSelect(opt); expanded = false },
                )
            }
        }
    }
}
