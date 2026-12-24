package app.skynet.tianwang.next

import kotlinx.coroutines.Dispatchers
import kotlinx.coroutines.async
import kotlinx.coroutines.coroutineScope
import kotlinx.coroutines.sync.Semaphore
import kotlinx.coroutines.sync.withPermit
import kotlinx.coroutines.withContext
import okhttp3.MediaType.Companion.toMediaType
import okhttp3.OkHttpClient
import okhttp3.Request
import okhttp3.RequestBody.Companion.toRequestBody
import org.json.JSONArray
import org.json.JSONObject
import java.io.File
import java.net.URLEncoder
import java.security.MessageDigest
import java.util.concurrent.TimeUnit

/**
 * 网页与卡片就地翻译：不依赖大模型或密钥，先探测可用通道再并发翻译。
 * 译文按内容指纹落磁盘缓存，命中缓存时不发请求；失败时保留原文并标注。
 */
object ArticleTranslator {
    private const val TTL = ResourceCachePolicy.TRANSLATION_TTL_MS
    private val client = OkHttpClient.Builder()
        .connectTimeout(4, TimeUnit.SECONDS)
        .readTimeout(6, TimeUnit.SECONDS)
        .build()

    private fun interface Channel {
        fun translate(text: String): String?
    }

    private val channels: List<Channel> by lazy {
        listOf(
            Channel { myMemory(it) },
            Channel { edge(it) },
            Channel { gtx(it) },
        )
    }

    @Volatile private var picked: Channel? = null
    @Volatile private var pickedAt: Long = 0L
    @Volatile private var failedAt: Long = 0L

    /** 用一句短语挑通道；挑中的缓存 10 分钟，全挂也只短暂缓存 15 秒便于重试。 */
    private fun pick(): Channel? {
        val now = System.currentTimeMillis()
        picked?.let { if (now - pickedAt < 10 * 60 * 1000L) return it }
        if (now - failedAt < 15 * 1000L) return null
        for (c in channels) {
            val v = runCatching { c.translate("Hello world") }.getOrNull()
            if (!v.isNullOrBlank() && !v.equals("Hello world", ignoreCase = true)) {
                picked = c
                pickedAt = now
                return c
            }
        }
        failedAt = now
        return null
    }

    /** 只看页面采样，英文为主才「自动」翻；用户手动点「中文」不走这个判断。 */
    fun isEnglish(samples: List<String>): Boolean {
        val s = samples.take(12).joinToString(" ").take(1200)
        if (s.length < 40) return false
        val latin = s.count { it.isLetter() && it.code < 128 }
        val han = s.count { it.code in 0x4e00..0x9fff }
        // 通道只支持 en→zh，排除其他非拉丁书写系统；英文中夹少量外来词仍判英文。
        val other = s.count {
            it.code in 0x0600..0x06FF || it.code in 0x3040..0x30FF || it.code in 0xAC00..0xD7AF
        }
        if (other * 4 > latin) return false
        return latin > 40 && han * 5 < latin
    }

    /** 浏览器插件式的那几行 JS：收集 / 回填 / 还原。 */
    fun injectScript(): String = """
(function(){
 if(window.__twReady) return;
 window.__twReady=true;
 window.__twNodes=[]; window.__twOrig=[];
 window.__twCollect=function(){
   window.__twNodes=[]; window.__twOrig=[];
   var out=[], skip=/^(SCRIPT|STYLE|NOSCRIPT|CODE|PRE|TEXTAREA|INPUT|SVG|CANVAS|NAV|FOOTER)$/;
   var w=document.createTreeWalker(document.body,NodeFilter.SHOW_TEXT,null,false), n;
   while((n=w.nextNode())){
     var p=n.parentNode;
     if(!p||skip.test(p.tagName)) continue;
     var t=(n.nodeValue||'').trim();
     if(t.length<2||t.length>500) continue;
     if(!/[A-Za-z]/.test(t)) continue;
     window.__twNodes.push(n); window.__twOrig.push(n.nodeValue); out.push(t);
     if(out.length>=30) break;
   }
   return JSON.stringify(out);
 };
 window.__twApply=function(json){
   try{
     var a=JSON.parse(json);
     for(var k in a){ var i=parseInt(k); if(window.__twNodes[i]&&a[k]) window.__twNodes[i].nodeValue=a[k]; }
     return 'ok';
   }catch(e){ return 'err'; }
 };
 window.__twRestore=function(){
   for(var i=0;i<window.__twNodes.length;i++){
     if(window.__twNodes[i]) window.__twNodes[i].nodeValue=window.__twOrig[i];
   }
   return 'ok';
 };
})();
""".trimIndent()

    /** 注入 + 收集合成一次调用，少一趟跨进程，也避免「注入还没跑完就收集」。 */
    fun collectScript(): String = injectScript() + "\nwindow.__twCollect();"

    /** 逐段并发翻，限 6 路；先查缓存，全部命中时离线也能直接返回。 */
    suspend fun translate(url: String, segs: List<String>): Result<Map<Int, String>> =
        withContext(Dispatchers.IO) {
            val bounded = segs.take(30)
            if (bounded.isEmpty()) return@withContext Result.success(emptyMap())
            val cached = loadCache(url)
            val allCached = HashMap<Int, String>()
            val todo = ArrayList<Pair<Int, String>>()
            bounded.forEachIndexed { i, s ->
                val hit = cached?.optString(i.toString(), "").orEmpty()
                if (hit.isNotBlank()) allCached[i] = hit else todo.add(i to s)
            }
            if (todo.isEmpty()) {
                return@withContext if (allCached.isEmpty()) {
                    Result.failure(IllegalStateException("翻译服务不可达"))
                } else Result.success(allCached)
            }
            val channel = pick()
                ?: return@withContext Result.failure(IllegalStateException("翻译服务不可达"))
            val gate = Semaphore(6)
            val out = HashMap<Int, String>(allCached)
            try {
                coroutineScope {
                    val jobs = todo.map { (i, s) ->
                        async {
                            gate.withPermit {
                                val v = runCatching { channel.translate(s) }.getOrNull()
                                if (!v.isNullOrBlank()) i to v else null
                            }
                        }
                    }
                    for (j in jobs) j.await()?.let { out[it.first] = it.second }
                }
            } catch (e: Exception) {
                return@withContext Result.failure(e)
            }
            if (out.size == allCached.size) {
                Result.failure(IllegalStateException("翻译服务暂时不可达"))
            } else {
                saveCache(url, out)
                Result.success(out)
            }
        }

    /** 纯逻辑：挑出需要翻译的英文卡片文案，跳过已处理过的卡片。 */
    fun cardPlan(
        cards: List<ResourceCard>,
        limit: Int = ResourceCachePolicy.MAX_TRANSLATE_CARDS,
    ): Map<String, List<String>> {
        val out = LinkedHashMap<String, List<String>>()
        for (c in cards) {
            if (out.size >= limit) break
            if (c.trNote.isNotBlank()) continue
            val texts = listOf(c.title, c.summary).filter { it.isNotBlank() }
            if (isEnglish(texts)) out[c.id] = texts
        }
        return out
    }

    /** 纯逻辑：回填译文；失败时显示原文并明确标注，不静默失败。 */
    fun mergeCardTranslations(
        cards: List<ResourceCard>,
        plan: Map<String, List<String>>,
        results: Map<String, Result<Map<Int, String>>>,
    ): List<ResourceCard> = cards.map { c ->
        val texts = plan[c.id] ?: return@map c
        val r = results[c.id] ?: return@map c
        val m = r.getOrNull()
        if (m == null || m.isEmpty()) return@map c.copy(trNote = "原文 · 翻译暂不可达")
        var titleZh = ""
        var summaryZh = ""
        var idx = 0
        if (c.title.isNotBlank()) { titleZh = m[idx].orEmpty(); idx++ }
        if (c.summary.isNotBlank()) { summaryZh = m[idx].orEmpty(); idx++ }
        if (titleZh.isBlank() && summaryZh.isBlank()) {
            c.copy(trNote = "原文 · 翻译暂不可达")
        } else {
            c.copy(
                titleZh = titleZh,
                summaryZh = summaryZh,
                trNote = if (titleZh.isNotBlank() && summaryZh.isNotBlank()) "已译成中文"
                else "部分已译 · 其余原文",
            )
        }
    }

    /** 批量翻译英文卡片；译文按内容指纹缓存，单次最多 30 段。 */
    suspend fun translateCards(
        cards: List<ResourceCard>,
        limit: Int = ResourceCachePolicy.MAX_TRANSLATE_CARDS,
    ): List<ResourceCard> {
        val plan = cardPlan(cards, limit)
        if (plan.isEmpty()) return cards
        val segs = ArrayList<String>()
        val ranges = LinkedHashMap<String, IntRange>()
        for ((id, texts) in plan) {
            val from = segs.size
            for (t in texts) {
                if (segs.size >= 30) break
                segs.add(t)
            }
            if (from < segs.size) ranges[id] = from until segs.size
        }
        if (segs.isEmpty()) return cards
        val key = "cards:" + ResourceLogic.sha256(segs.joinToString("\u0000")).take(24)
        val result = runCatching { translate(key, segs).getOrThrow() }
        val results = HashMap<String, Result<Map<Int, String>>>()
        for ((id, range) in ranges) {
            results[id] = result.map { all ->
                range.associate { i -> i - range.first to all[i].orEmpty() }
                    .filterValues { it.isNotBlank() }
            }
        }
        return mergeCardTranslations(cards, plan, results)
    }

    /** 纯逻辑：挑出需要翻译的英文预览文案。 */
    fun previewPlan(
        previews: Map<String, LinkPreview>,
        limit: Int = ResourceCachePolicy.MAX_TRANSLATE_PREVIEWS,
    ): Map<String, List<String>> {
        val out = LinkedHashMap<String, List<String>>()
        for ((url, p) in previews) {
            if (out.size >= limit) break
            if (p.trNote.isNotBlank()) continue
            val texts = listOf(p.title, p.description).filter { it.isNotBlank() }
            if (isEnglish(texts)) out[url] = texts
        }
        return out
    }

    /** 纯逻辑：回填预览译文；失败时保留原文并明确标注。 */
    fun mergePreviewTranslations(
        previews: Map<String, LinkPreview>,
        plan: Map<String, List<String>>,
        results: Map<String, Result<Map<Int, String>>>,
    ): Map<String, LinkPreview> {
        val out = HashMap(previews)
        for ((url, texts) in plan) {
            val p = previews[url] ?: continue
            val m = results[url]?.getOrNull()
            if (m == null || m.isEmpty()) {
                out[url] = p.copy(trNote = "原文 · 翻译暂不可达")
                continue
            }
            var titleZh = ""
            var descZh = ""
            var idx = 0
            if (p.title.isNotBlank()) { titleZh = m[idx].orEmpty(); idx++ }
            if (p.description.isNotBlank()) { descZh = m[idx].orEmpty(); idx++ }
            out[url] = p.copy(
                titleZh = titleZh,
                descriptionZh = descZh,
                trNote = if (titleZh.isNotBlank() || descZh.isNotBlank()) "已译成中文"
                else "原文 · 翻译暂不可达",
            )
        }
        return out
    }

    /** 批量翻译英文预览；失败或离线保留原文并标注。 */
    suspend fun translatePreviews(
        previews: Map<String, LinkPreview>,
        limit: Int = ResourceCachePolicy.MAX_TRANSLATE_PREVIEWS,
    ): Map<String, LinkPreview> {
        val plan = previewPlan(previews, limit)
        if (plan.isEmpty()) return previews
        val segs = ArrayList<String>()
        val ranges = LinkedHashMap<String, IntRange>()
        for ((url, texts) in plan) {
            val from = segs.size
            for (t in texts) {
                if (segs.size >= 30) break
                segs.add(t)
            }
            if (from < segs.size) ranges[url] = from until segs.size
        }
        if (segs.isEmpty()) return previews
        val key = "previews:" + ResourceLogic.sha256(segs.joinToString("\u0000")).take(24)
        val result = runCatching { translate(key, segs).getOrThrow() }
        val results = HashMap<String, Result<Map<Int, String>>>()
        for ((url, range) in ranges) {
            results[url] = result.map { all ->
                range.associate { i -> i - range.first to all[i].orEmpty() }
                    .filterValues { it.isNotBlank() }
            }
        }
        return mergePreviewTranslations(previews, plan, results)
    }

    /** 公开翻译端点之一：Google gtx，无需密钥。 */
    private fun gtx(text: String): String? {
        val u = "https://translate.googleapis.com/translate_a/single" +
            "?client=gtx&sl=auto&tl=zh-CN&dt=t&q=" +
            URLEncoder.encode(text.take(450), "UTF-8")
        val req = Request.Builder().url(u)
            .header("User-Agent", "Mozilla/5.0 (Linux; Android 13)")
            .build()
        client.newCall(req).execute().use { r ->
            if (!r.isSuccessful) return null
            val body = r.body?.string() ?: return null
            val outer = runCatching { JSONArray(body).optJSONArray(0) }.getOrNull() ?: return null
            val sb = StringBuilder()
            for (i in 0 until outer.length()) {
                val seg = outer.optJSONArray(i) ?: continue
                seg.optJSONArray(0)?.optString(0)?.let { sb.append(it) }
            }
            return sb.toString().takeIf { it.isNotBlank() }
        }
    }

    @Volatile private var edgeToken: String = ""
    @Volatile private var edgeAt: Long = 0L

    /** 浏览器翻译插件常用的匿名通道：先拿临时令牌，再 POST 翻译，同样无需密钥。 */
    private fun edgeAuth(): String? {
        if (edgeToken.isNotBlank() && System.currentTimeMillis() - edgeAt < 8 * 60 * 1000L) {
            return edgeToken
        }
        val req = Request.Builder().url("https://edge.microsoft.com/translate/auth").build()
        client.newCall(req).execute().use { r ->
            if (!r.isSuccessful) return null
            val t = r.body?.string()?.trim().orEmpty()
            if (t.isBlank()) return null
            edgeToken = t
            edgeAt = System.currentTimeMillis()
            return t
        }
    }

    private fun edge(text: String): String? {
        val token = edgeAuth() ?: return null
        val body = JSONArray().put(JSONObject().put("Text", text.take(450))).toString()
            .toRequestBody("application/json".toMediaType())
        val req = Request.Builder()
            .url("https://api-edge.cognitive.microsofttranslator.com/translate" +
                "?from=en&to=zh-Hans&api-version=3.0")
            .header("Authorization", "Bearer $token")
            .header("Content-Type", "application/json")
            .post(body)
            .build()
        client.newCall(req).execute().use { r ->
            if (!r.isSuccessful) return null
            val raw = r.body?.string() ?: return null
            return runCatching {
                JSONArray(raw).optJSONObject(0)
                    ?.optJSONArray("translations")?.optJSONObject(0)?.optString("text")
            }.getOrNull()?.takeIf { it.isNotBlank() }
        }
    }

    /** 备用端点：MyMemory，同样无需密钥。 */
    private fun myMemory(text: String): String? {
        val u = "https://api.mymemory.translated.net/get?q=" +
            URLEncoder.encode(text.take(450), "UTF-8") + "&langpair=en|zh-CN"
        val req = Request.Builder().url(u).build()
        client.newCall(req).execute().use { r ->
            if (!r.isSuccessful) return null
            val body = r.body?.string() ?: return null
            return runCatching {
                JSONObject(body).optJSONObject("responseData")?.optString("translatedText")
            }.getOrNull()?.takeIf { it.isNotBlank() && !it.startsWith("MYMEMORY WARNING", true) }
        }
    }

    private fun sha1(s: String): String =
        MessageDigest.getInstance("SHA-1").digest(s.toByteArray())
            .joinToString("") { "%02x".format(it) }

    private fun cacheFile(url: String): File =
        File(File(App.ctx.cacheDir, "trans").apply { mkdirs() }, sha1(url) + ".json")

    private fun loadCache(url: String): JSONObject? {
        val f = cacheFile(url)
        if (!f.exists() || System.currentTimeMillis() - f.lastModified() > TTL) return null
        return runCatching { JSONObject(f.readText()) }.getOrNull()
    }

    private fun saveCache(url: String, map: Map<Int, String>) {
        val o = JSONObject()
        for ((k, v) in map) o.put(k.toString(), v)
        runCatching { cacheFile(url).writeText(o.toString()) }
    }

    /** 清理过期与超量的译文缓存文件。 */
    fun sweepCache(now: Long = System.currentTimeMillis()) {
        val dir = File(App.ctx.cacheDir, "trans")
        val files = dir.listFiles()?.toList().orEmpty()
        val expired = files.filter { now - it.lastModified() > TTL }
        expired.forEach { runCatching { it.delete() } }
        val live = (files - expired.toSet()).sortedBy { it.lastModified() }
        val excess = live.size - ResourceCachePolicy.MAX_TRANSLATION_FILES
        if (excess > 0) live.take(excess).forEach { runCatching { it.delete() } }
    }
}
