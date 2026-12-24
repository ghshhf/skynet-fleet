package app.skynet.tianwang.next

import android.Manifest
import android.content.ClipData
import android.content.ClipboardManager
import android.content.Context
import android.content.pm.PackageManager
import androidx.activity.compose.rememberLauncherForActivityResult
import androidx.activity.result.contract.ActivityResultContracts
import androidx.compose.animation.AnimatedVisibility
import androidx.compose.animation.animateContentSize
import androidx.compose.foundation.background
import androidx.compose.foundation.border
import androidx.compose.foundation.clickable
import androidx.compose.foundation.layout.Arrangement
import androidx.compose.foundation.layout.Box
import androidx.compose.foundation.layout.Column
import androidx.compose.foundation.layout.IntrinsicSize
import androidx.compose.foundation.layout.Row
import androidx.compose.foundation.layout.Spacer
import androidx.compose.foundation.layout.fillMaxHeight
import androidx.compose.foundation.layout.fillMaxSize
import androidx.compose.foundation.layout.fillMaxWidth
import androidx.compose.foundation.layout.height
import androidx.compose.foundation.layout.imePadding
import androidx.compose.foundation.layout.padding
import androidx.compose.foundation.layout.size
import androidx.compose.foundation.layout.width
import androidx.compose.foundation.layout.widthIn
import androidx.compose.foundation.lazy.LazyColumn
import androidx.compose.foundation.lazy.items
import androidx.compose.foundation.lazy.rememberLazyListState
import androidx.compose.foundation.shape.CircleShape
import androidx.compose.foundation.shape.RoundedCornerShape
import androidx.compose.foundation.text.KeyboardOptions
import androidx.compose.material.icons.Icons
import androidx.compose.material.icons.filled.ArrowUpward
import androidx.compose.material.icons.filled.Bolt
import androidx.compose.material.icons.filled.Check
import androidx.compose.material.icons.filled.Close
import androidx.compose.material.icons.filled.Cloud
import androidx.compose.material.icons.filled.ExpandLess
import androidx.compose.material.icons.filled.ExpandMore
import androidx.compose.material.icons.filled.Memory
import androidx.compose.material.icons.filled.Mic
import androidx.compose.material.icons.filled.SmartToy
import androidx.compose.material.icons.filled.Stop
import androidx.compose.material.icons.filled.VolumeOff
import androidx.compose.material.icons.filled.VolumeUp
import androidx.compose.material3.AssistChip
import androidx.compose.material3.AssistChipDefaults
import androidx.compose.material3.CircularProgressIndicator
import androidx.compose.material3.HorizontalDivider
import androidx.compose.material3.Icon
import androidx.compose.material3.IconButton
import androidx.compose.material3.MaterialTheme
import androidx.compose.material3.Surface
import androidx.compose.material3.Text
import androidx.compose.material3.TextField
import androidx.compose.material3.TextFieldDefaults
import androidx.compose.runtime.Composable
import androidx.compose.runtime.DisposableEffect
import androidx.compose.runtime.LaunchedEffect
import androidx.compose.runtime.getValue
import androidx.compose.runtime.mutableStateOf
import androidx.compose.runtime.remember
import androidx.compose.runtime.rememberCoroutineScope
import androidx.compose.runtime.setValue
import androidx.compose.ui.Alignment
import androidx.compose.ui.Modifier
import androidx.compose.ui.draw.clip
import androidx.compose.ui.graphics.Color
import androidx.compose.ui.platform.LocalContext
import androidx.compose.ui.text.font.FontWeight
import androidx.compose.ui.text.input.ImeAction
import androidx.compose.ui.unit.dp
import androidx.compose.ui.unit.sp
import androidx.core.content.ContextCompat
import kotlinx.coroutines.Dispatchers
import kotlinx.coroutines.launch
import kotlinx.coroutines.withContext

/**
 * 聊天页。这块是「照 Operit 抄」抄得最实的一处，抄的是**信息层级**而不是像素：
 *
 *   1. 助手消息不用气泡包起来，直接排在底上——气泡会把它框成一"段话"，
 *      而它其实是一串动作 + 一段结论；
 *   2. 思维链单独一层、默认收起，点开才看。它属于"我想知道过程时才有用"的东西，
 *      默认展开会把人淹掉；
 *   3. 每次工具调用一张卡片，显示 名字 / 参数 / 结果 / 耗时 / 状态色。
 *      用户真正想知道的是"它到底动了我机器上的什么"，不给这个就只是聊天壳子。
 */
@Composable
fun ChatScreen(
    msgs: List<ChatMsg>,
    model: ModelProfile?,
    busy: Boolean,
    onPickModel: () -> Unit,
    onSend: (String) -> Unit,
    onStop: () -> Unit,
    onOpenSettings: () -> Unit,
    speakOn: Boolean = false,
    onToggleSpeak: () -> Unit = {},
    modifier: Modifier = Modifier,
) {
    var draft by remember { mutableStateOf("") }
    val list = rememberLazyListState()
    val ctx = LocalContext.current
    val scope = rememberCoroutineScope()
    var recording by remember { mutableStateOf(false) }
    var voiceBusy by remember { mutableStateOf(false) }
    var voiceErr by remember { mutableStateOf("") }

    suspend fun startVoice() {
        // 先掐掉 TTS，不然喇叭里的声音会被麦克风收回去，识别成上一句回答。
        Speech.stop()
        val r = VoiceInput.start()
        if (r.isSuccess) {
            recording = true
            voiceErr = ""
        } else {
            recording = false
            voiceErr = "录音起不来：${r.exceptionOrNull()?.message ?: "未知原因"}"
        }
    }

    suspend fun stopVoice() {
        recording = false
        val file = VoiceInput.stop()
        if (file == null) {
            voiceErr = "没录到声音，或太短（至少说半秒）"
            return
        }
        voiceBusy = true
        try {
            val wav = withContext(Dispatchers.IO) { file.readBytes() }
            val text = Net.recognize(wav).trim()
            if (text.isBlank()) voiceErr = "没识别出文字，再说清楚一点"
            else {
                draft = text
                voiceErr = ""
            }
        } catch (e: Exception) {
            voiceErr = "识别失败：${e.message ?: e.javaClass.simpleName}"
        } finally {
            voiceBusy = false
            file.delete()
        }
    }

    val micPermission = rememberLauncherForActivityResult(
        ActivityResultContracts.RequestPermission(),
    ) { granted ->
        if (granted) {
            scope.launch { startVoice() }
        } else {
            voiceErr = "没有麦克风权限。到系统设置里给「天网 Next」开录音。"
        }
    }
    val onMic: () -> Unit = {
        when {
            recording -> scope.launch { stopVoice() }
            busy || voiceBusy -> Unit
            ContextCompat.checkSelfPermission(ctx, Manifest.permission.RECORD_AUDIO)
                == PackageManager.PERMISSION_GRANTED -> scope.launch { startVoice() }
            else -> micPermission.launch(Manifest.permission.RECORD_AUDIO)
        }
    }

    DisposableEffect(Unit) {
        onDispose {
            // 页面切走时直接让录音线程退出；不要在这里做 suspend join。
            VoiceInput.abort()
        }
    }

    // 新消息到了就贴底（没有这条，流式输出会推到屏幕外面去）
    LaunchedEffect(msgs.size, msgs.lastOrNull()?.text?.length) {
        if (msgs.isNotEmpty()) list.animateScrollToItem(msgs.lastIndex)
    }

    Column(modifier.fillMaxSize()) {
        ModelBar(model, onPickModel, speakOn, onToggleSpeak)

        if (msgs.isEmpty()) {
            // 🔴 空态就是空态。旧版这里塞了两条假对话（含假的工具调用和假结果），
            // 让人以为「刚才真跑过 fleet.nodes」—— 那是整个 app 最像空壳的地方。
            Box(Modifier.weight(1f).fillMaxWidth(), contentAlignment = Alignment.Center) {
                Column(
                    Modifier.padding(horizontal = 32.dp),
                    horizontalAlignment = Alignment.CenterHorizontally,
                ) {
                    Text("还没有对话", fontSize = 15.sp, fontWeight = FontWeight.Medium,
                        color = MaterialTheme.colorScheme.onSurface)
                    Spacer(Modifier.height(8.dp))
                    Text(
                        if (model == null) "先在「模型」页挑一个模型：本地 GGUF 或者云侧网关。"
                        else "当前用 ${model.label}。本地模型断网也能答，不出手机。",
                        fontSize = 12.sp, lineHeight = 19.sp,
                        color = MaterialTheme.colorScheme.onSurfaceVariant,
                        textAlign = androidx.compose.ui.text.style.TextAlign.Center,
                    )
                }
            }
        } else {
            LazyColumn(
                state = list,
                modifier = Modifier.weight(1f).fillMaxWidth(),
                contentPadding = androidx.compose.foundation.layout.PaddingValues(
                    start = 14.dp, end = 14.dp, top = 10.dp, bottom = 14.dp,
                ),
                verticalArrangement = Arrangement.spacedBy(18.dp),
            ) {
                items(msgs, key = { it.id }) { m ->
                    when (m.role) {
                        ChatMsg.Role.USER -> UserBubble(m.text)
                        ChatMsg.Role.ASSISTANT -> AssistantBlock(m)
                        ChatMsg.Role.SYSTEM -> SystemNote(m.text)
                    }
                }
            }
        }

        Composer(
            draft, { draft = it },
            busy = busy,
            canSend = model != null,
            onSend = {
                val t = draft.trim()
                if (t.isNotEmpty()) { onSend(t); draft = "" }
            },
            onStop = onStop,
            recording = recording,
            voiceBusy = voiceBusy,
            voiceErr = voiceErr,
            onVoice = onMic,
        )
    }
}

/* ---------------------------------- 顶栏 ---------------------------------- */

@Composable
private fun ModelBar(
    model: ModelProfile?,
    onPick: () -> Unit,
    speakOn: Boolean = false,
    onToggleSpeak: () -> Unit = {},
) {
    val isLocal = model?.kind == BackendKind.LOCAL
    Row(
        Modifier.fillMaxWidth()
            .background(MaterialTheme.colorScheme.surface)
            .clickable(onClick = onPick)
            .padding(horizontal = 14.dp, vertical = 9.dp),
        verticalAlignment = Alignment.CenterVertically,
    ) {
        Icon(
            if (isLocal) Icons.Filled.Memory else Icons.Filled.Cloud,
            contentDescription = null,
            tint = if (model == null) StatusColors.idle
                   else if (isLocal) StatusColors.ok else MaterialTheme.colorScheme.primary,
            modifier = Modifier.size(15.dp),
        )
        Spacer(Modifier.width(7.dp))
        Text(
            model?.label ?: "未选模型",
            fontSize = 12.5.sp,
            fontWeight = FontWeight.Medium,
            color = MaterialTheme.colorScheme.onSurface,
        )
        Spacer(Modifier.width(7.dp))
        Text(
            when {
                model == null -> "点这里去挑一个"
                isLocal -> "本地 · 断网可用"
                else -> "云端 · 长上下文"
            },
            fontSize = 11.sp,
            color = MaterialTheme.colorScheme.onSurfaceVariant,
        )
        Spacer(Modifier.weight(1f))
        // 喇叭 = 开不开她出声（总纲第 1 条的开关）。放对话页顶栏而不是设置页：
        // 这是「这一句要不要念」的事，跑设置里翻两页就没人用了。
        IconButton(onClick = onToggleSpeak, modifier = Modifier.size(30.dp)) {
            Icon(
                if (speakOn) Icons.Filled.VolumeUp else Icons.Filled.VolumeOff,
                contentDescription = if (speakOn) "关闭朗读" else "开启朗读",
                tint = if (speakOn) MaterialTheme.colorScheme.primary
                       else MaterialTheme.colorScheme.onSurfaceVariant,
                modifier = Modifier.size(17.dp),
            )
        }
        Icon(
            Icons.Filled.ExpandMore, contentDescription = "切换模型",
            tint = MaterialTheme.colorScheme.onSurfaceVariant, modifier = Modifier.size(18.dp),
        )
    }
    HorizontalDivider(color = MaterialTheme.colorScheme.outline)
}

/* ---------------------------------- 消息 ---------------------------------- */

@Composable
private fun UserBubble(text: String) {
    Row(Modifier.fillMaxWidth(), horizontalArrangement = Arrangement.End) {
        Surface(
            color = MaterialTheme.colorScheme.primaryContainer,
            shape = RoundedCornerShape(16.dp, 16.dp, 4.dp, 16.dp),
            modifier = Modifier.widthIn(max = 300.dp),
        ) {
            Text(
                text,
                modifier = Modifier.padding(horizontal = 14.dp, vertical = 10.dp),
                style = MaterialTheme.typography.bodyLarge,
                color = MaterialTheme.colorScheme.onPrimaryContainer,
            )
        }
    }
}

@Composable
private fun SystemNote(text: String) {
    Text(
        text,
        modifier = Modifier.fillMaxWidth().padding(vertical = 2.dp),
        fontSize = 11.5.sp,
        color = MaterialTheme.colorScheme.onSurfaceVariant,
    )
}

@Composable
private fun AssistantBlock(m: ChatMsg) {
    var thoughtOpen by remember { mutableStateOf(false) }

    Row(Modifier.fillMaxWidth().height(IntrinsicSize.Min)) {
        // 左侧一条竖线代替头像：省空间，又让人一眼看出"这一整段是它做的"
        Box(
            Modifier.width(2.dp).fillMaxHeight()
                .background(MaterialTheme.colorScheme.primary.copy(alpha = 0.35f))
        )
        Spacer(Modifier.width(11.dp))

        Column(Modifier.weight(1f)) {
            if (m.thought.isNotBlank()) {
                ThoughtStrip(m.thought, thoughtOpen) { thoughtOpen = !thoughtOpen }
                Spacer(Modifier.height(10.dp))
            }

            m.tools.forEachIndexed { i, t ->
                ToolCard(t)
                if (i != m.tools.lastIndex) Spacer(Modifier.height(7.dp))
            }
            if (m.tools.isNotEmpty()) Spacer(Modifier.height(11.dp))

            if (m.text.isNotBlank()) {
                MarkdownLite(m.text)
            }
            // 实测性能：不写「很快」「有点慢」这种词，直接把数字摆出来
            m.stats?.let { st ->
                Spacer(Modifier.height(6.dp))
                Text(
                    buildString {
                        if (st.firstMs >= 0) append("首字 ${st.firstMs}ms · ")
                        append("${st.tokens} token")
                        if (st.tokPerSec > 0) append(" · ${String.format("%.1f", st.tokPerSec)} tok/s")
                    },
                    fontSize = 10.sp,
                    fontFamily = androidx.compose.ui.text.font.FontFamily.Monospace,
                    color = MaterialTheme.colorScheme.onSurfaceVariant,
                )
            }
            if (m.streaming) {
                Spacer(Modifier.height(6.dp))
                TypingDots()
            }
            if (m.failed.isNotBlank()) {
                Spacer(Modifier.height(6.dp))
                Text(m.failed, fontSize = 12.sp, color = MaterialTheme.colorScheme.error)
            }
        }
    }
}

/** 思维链：一行摘要 + 展开全文。摘要取第一句，够让人判断"要不要展开"。 */
@Composable
private fun ThoughtStrip(text: String, open: Boolean, toggle: () -> Unit) {
    val head = text.lineSequence().firstOrNull()?.take(48) ?: ""
    Column(
        Modifier.fillMaxWidth()
            .clip(RoundedCornerShape(8.dp))
            .background(MaterialTheme.colorScheme.surfaceVariant.copy(alpha = 0.5f))
            .clickable(onClick = toggle)
            .padding(horizontal = 10.dp, vertical = 7.dp)
            .animateContentSize(),
    ) {
        Row(verticalAlignment = Alignment.CenterVertically) {
            Icon(
                Icons.Filled.Bolt, null,
                tint = MaterialTheme.colorScheme.onSurfaceVariant,
                modifier = Modifier.size(12.dp),
            )
            Spacer(Modifier.width(6.dp))
            Text(
                if (open) "思考过程" else "思考：$head…",
                fontSize = 11.5.sp,
                color = MaterialTheme.colorScheme.onSurfaceVariant,
                modifier = Modifier.weight(1f),
            )
            Icon(
                if (open) Icons.Filled.ExpandLess else Icons.Filled.ExpandMore,
                null, tint = MaterialTheme.colorScheme.onSurfaceVariant,
                modifier = Modifier.size(15.dp),
            )
        }
        AnimatedVisibility(open) {
            Text(
                text,
                modifier = Modifier.padding(top = 7.dp),
                fontSize = 12.sp,
                lineHeight = 18.sp,
                color = MaterialTheme.colorScheme.onSurfaceVariant,
            )
        }
    }
}

/** 工具卡片。状态用色条 + 小圆点表示，不用整卡换色（整卡换色太吵）。 */
@Composable
private fun ToolCard(t: ToolCall) {
    var open by remember { mutableStateOf(false) }
    val (dot, label) = when (t.state) {
        ToolCall.State.RUNNING -> StatusColors.running to "运行中"
        ToolCall.State.OK -> StatusColors.ok to "完成"
        ToolCall.State.FAIL -> StatusColors.fail to "失败"
    }

    Column(
        Modifier.fillMaxWidth()
            .clip(RoundedCornerShape(10.dp))
            .border(1.dp, MaterialTheme.colorScheme.outline, RoundedCornerShape(10.dp))
            .background(MaterialTheme.colorScheme.surface)
            .clickable { open = !open }
            .animateContentSize()
            .padding(horizontal = 11.dp, vertical = 9.dp),
    ) {
        Row(verticalAlignment = Alignment.CenterVertically) {
            Box(Modifier.size(6.dp).clip(CircleShape).background(dot))
            Spacer(Modifier.width(8.dp))
            Text(
                t.name,
                fontSize = 12.5.sp,
                fontWeight = FontWeight.Medium,
                color = MaterialTheme.colorScheme.onSurface,
                modifier = Modifier.weight(1f),
            )
            if (t.state == ToolCall.State.RUNNING) {
                CircularProgressIndicator(
                    Modifier.size(11.dp), strokeWidth = 1.5.dp, color = dot,
                )
                Spacer(Modifier.width(7.dp))
            }
            Text(label, fontSize = 10.5.sp, color = dot)
            if (t.ms > 0) {
                Spacer(Modifier.width(7.dp))
                Text("${t.ms}ms", fontSize = 10.5.sp,
                    color = MaterialTheme.colorScheme.onSurfaceVariant)
            }
            Spacer(Modifier.width(4.dp))
            Icon(
                if (open) Icons.Filled.ExpandLess else Icons.Filled.ExpandMore,
                null, tint = MaterialTheme.colorScheme.onSurfaceVariant,
                modifier = Modifier.size(15.dp),
            )
        }
        AnimatedVisibility(open) {
            Column(Modifier.padding(top = 8.dp)) {
                if (t.args.isNotBlank()) {
                    Text("参数", fontSize = 10.sp,
                        color = MaterialTheme.colorScheme.onSurfaceVariant)
                    Text(t.args, style = MonoStyle, modifier = Modifier.padding(top = 2.dp))
                }
                if (t.result.isNotBlank()) {
                    Spacer(Modifier.height(7.dp))
                    Text("结果", fontSize = 10.sp,
                        color = MaterialTheme.colorScheme.onSurfaceVariant)
                    Text(t.result, style = MonoStyle, modifier = Modifier.padding(top = 2.dp))
                }
            }
        }
    }
}

/**
 * 极简 Markdown：只认 **粗体**、`行内代码`、- 列表、以及围栏代码块。
 *
 * 为什么不直接引第三方 markdown 渲染库：那类库基本都带一整套 CommonMark 解析器
 * （几百 KB + 一次全量 parse），而模型实际吐的 90% 就是这四样。
 * 真需要渲染表格/公式时再换，不要一开始就为"完备"付代价。
 */
@Composable
fun MarkdownLite(text: String) {
    val blocks = remember(text) { parseBlocks(text) }
    Column(verticalArrangement = Arrangement.spacedBy(5.dp)) {
        blocks.forEach { b ->
            when (b) {
                is Block.Code -> CodeBlock(b.lang, b.code)
                is Block.Paragraph -> Text(
                    inlineish(b.text),
                    style = MaterialTheme.typography.bodyLarge,
                    color = MaterialTheme.colorScheme.onSurface,
                )
                is Block.Bullet -> Row {
                    Text("·  ", color = MaterialTheme.colorScheme.primary,
                        style = MaterialTheme.typography.bodyLarge)
                    Text(inlineish(b.text), style = MaterialTheme.typography.bodyLarge,
                        color = MaterialTheme.colorScheme.onSurface)
                }
            }
        }
    }
}

private sealed interface Block {
    data class Paragraph(val text: String) : Block
    data class Bullet(val text: String) : Block
    data class Code(val lang: String, val code: String) : Block
}

private fun parseBlocks(src: String): List<Block> {
    val out = mutableListOf<Block>()
    val lines = src.replace("\r\n", "\n").split("\n")
    var i = 0
    val buf = StringBuilder()

    fun flush() {
        if (buf.isNotBlank()) out.add(Block.Paragraph(buf.toString().trim()))
        buf.clear()
    }

    while (i < lines.size) {
        val ln = lines[i]
        if (ln.trimStart().startsWith("```")) {
            flush()
            val lang = ln.trim().removePrefix("```").trim()
            val code = StringBuilder()
            i++
            while (i < lines.size && !lines[i].trimStart().startsWith("```")) {
                code.appendLine(lines[i]); i++
            }
            i++                              // 跳过收尾的 ```
            out.add(Block.Code(lang, code.toString().trimEnd()))
            continue
        }
        if (ln.trimStart().startsWith("- ") || ln.trimStart().startsWith("* ")) {
            flush()
            out.add(Block.Bullet(ln.trim().substring(2)))
            i++
            continue
        }
        if (ln.isBlank()) { flush(); i++; continue }
        if (buf.isNotEmpty()) buf.append("\n")
        buf.append(ln)
        i++
    }
    flush()
    return out
}

/** 把 **粗体** 和 `代码` 变成 AnnotatedString。粗体真加粗，行内代码只换等宽+底色。 */
@Composable
private fun inlineish(s: String) = androidx.compose.ui.text.buildAnnotatedString {
    var i = 0
    while (i < s.length) {
        when {
            s.startsWith("**", i) -> {
                val end = s.indexOf("**", i + 2)
                if (end < 0) { append(s.substring(i)); return@buildAnnotatedString }
                pushStyle(androidx.compose.ui.text.SpanStyle(fontWeight = FontWeight.Bold))
                append(s.substring(i + 2, end))
                pop()
                i = end + 2
            }
            s[i] == '`' -> {
                val end = s.indexOf('`', i + 1)
                if (end < 0) { append(s.substring(i)); return@buildAnnotatedString }
                pushStyle(
                    androidx.compose.ui.text.SpanStyle(
                        fontFamily = androidx.compose.ui.text.font.FontFamily.Monospace,
                        fontSize = 13.sp,
                        background = Color(0x22FFFFFF),
                    )
                )
                append(s.substring(i + 1, end))
                pop()
                i = end + 1
            }
            else -> { append(s[i]); i++ }
        }
    }
}

@Composable
private fun CodeBlock(lang: String, code: String) {
    val ctx = LocalContext.current
    var copied by remember { mutableStateOf(false) }
    Column(
        Modifier.fillMaxWidth()
            .clip(RoundedCornerShape(8.dp))
            .background(Color(0xFF0A0D11))
            .border(1.dp, MaterialTheme.colorScheme.outline, RoundedCornerShape(8.dp)),
    ) {
        Row(
            Modifier.fillMaxWidth().background(MaterialTheme.colorScheme.surfaceVariant)
                .padding(horizontal = 10.dp, vertical = 5.dp),
            verticalAlignment = Alignment.CenterVertically,
        ) {
            Text(
                if (lang.isBlank()) "code" else lang,
                fontSize = 10.sp,
                color = MaterialTheme.colorScheme.onSurfaceVariant,
                modifier = Modifier.weight(1f),
            )
            Text(
                if (copied) "已复制" else "复制",
                fontSize = 10.sp,
                color = MaterialTheme.colorScheme.primary,
                modifier = Modifier
                    .clickable {
                        val cm = ctx.getSystemService(Context.CLIPBOARD_SERVICE) as? ClipboardManager
                            ?: return@clickable
                        cm.setPrimaryClip(ClipData.newPlainText("代码", code))
                        copied = true
                    }
                    .padding(horizontal = 4.dp, vertical = 2.dp),
            )
        }
        Text(
            code,
            style = MonoStyle,
            modifier = Modifier.padding(horizontal = 11.dp, vertical = 9.dp),
        )
    }
}

@Composable
private fun TypingDots() {
    Row(verticalAlignment = Alignment.CenterVertically) {
        CircularProgressIndicator(
            Modifier.size(11.dp), strokeWidth = 1.5.dp,
            color = MaterialTheme.colorScheme.primary,
        )
        Spacer(Modifier.width(7.dp))
        Text("生成中", fontSize = 11.sp, color = MaterialTheme.colorScheme.onSurfaceVariant)
    }
}

/* --------------------------------- 输入区 --------------------------------- */

@Composable
private fun Composer(
    draft: String,
    onDraft: (String) -> Unit,
    busy: Boolean,
    canSend: Boolean,
    onSend: () -> Unit,
    onStop: () -> Unit,
    recording: Boolean,
    voiceBusy: Boolean,
    voiceErr: String,
    onVoice: () -> Unit,
) {
    val can = draft.isNotBlank() && canSend && !busy
    Column(
        Modifier.fillMaxWidth()
            .background(MaterialTheme.colorScheme.surface)
            .imePadding(),
    ) {
        HorizontalDivider(color = MaterialTheme.colorScheme.outline)
        if (recording || voiceBusy || voiceErr.isNotBlank()) {
            Text(
                when {
                    recording -> "录音中… 再点麦克风结束"
                    voiceBusy -> "识别中…"
                    else -> voiceErr
                },
                modifier = Modifier.fillMaxWidth().padding(start = 14.dp, end = 14.dp, top = 6.dp),
                fontSize = 11.sp,
                color = if (voiceErr.isNotBlank() && !recording && !voiceBusy) {
                    MaterialTheme.colorScheme.error
                } else {
                    MaterialTheme.colorScheme.onSurfaceVariant
                },
            )
        }
        Row(
            Modifier.fillMaxWidth().padding(start = 6.dp, end = 8.dp, top = 7.dp, bottom = 8.dp),
            verticalAlignment = Alignment.Bottom,
        ) {
            IconButton(onClick = onVoice,
                enabled = !voiceBusy && (recording || !busy)) {
                Icon(
                    if (recording) Icons.Filled.Stop else Icons.Filled.Mic,
                    if (recording) "结束录音" else "语音输入",
                    tint = when {
                        recording -> StatusColors.fail
                        voiceBusy -> MaterialTheme.colorScheme.onSurfaceVariant.copy(alpha = 0.4f)
                        else -> MaterialTheme.colorScheme.primary
                    },
                )
            }
            TextField(
                value = draft,
                onValueChange = onDraft,
                modifier = Modifier.weight(1f),
                placeholder = {
                    Text(
                        when {
                            !canSend -> "先去挑一个模型"
                            busy -> "正在生成…（可点右边停止）"
                            else -> "说点什么，或让它动手"
                        },
                        fontSize = 14.sp, color = MaterialTheme.colorScheme.onSurfaceVariant,
                    )
                },
                maxLines = 5,
                shape = RoundedCornerShape(20.dp),
                textStyle = MaterialTheme.typography.bodyLarge,
                keyboardOptions = KeyboardOptions(imeAction = ImeAction.Default),
                colors = TextFieldDefaults.colors(
                    focusedContainerColor = MaterialTheme.colorScheme.surfaceVariant,
                    unfocusedContainerColor = MaterialTheme.colorScheme.surfaceVariant,
                    focusedIndicatorColor = Color.Transparent,
                    unfocusedIndicatorColor = Color.Transparent,
                ),
            )
            Spacer(Modifier.width(7.dp))
            // 🔴 busy 时这个按钮变「停止」：手机上模型一旦开始胡写，用户必须能掐断，
            //    否则只能锁屏杀进程 —— 而杀进程会连带丢掉这一轮已经生成的内容。
            Surface(
                color = when {
                    busy -> StatusColors.fail
                    can -> MaterialTheme.colorScheme.primary
                    else -> MaterialTheme.colorScheme.surfaceVariant
                },
                shape = CircleShape,
                modifier = Modifier.size(40.dp).clickable(enabled = busy || can) {
                    if (busy) onStop() else onSend()
                },
            ) {
                Box(Modifier.fillMaxSize(), contentAlignment = Alignment.Center) {
                    Icon(
                        if (busy) Icons.Filled.Stop else Icons.Filled.ArrowUpward,
                        if (busy) "停止" else "发送",
                        tint = when {
                            busy -> Color.White
                            can -> MaterialTheme.colorScheme.onPrimary
                            else -> MaterialTheme.colorScheme.onSurfaceVariant
                        },
                        modifier = Modifier.size(19.dp),
                    )
                }
            }
        }
    }
}
