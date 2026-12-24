package app.skynet.tianwang.next

import org.json.JSONObject
import java.net.URI
import java.net.URLDecoder
import java.net.URLEncoder
import java.security.MessageDigest
import java.text.SimpleDateFormat
import java.util.Date
import java.util.Locale

/**
 * 资源缓存的统一参数：有效期、容量、批量与关联数据上限集中在这里。
 */
object ResourceCachePolicy {
    const val TTL_MS = 7 * 24 * 3600_000L
    const val MAX_ENTRIES = 600
    const val MAX_BYTES = 24L * 1024 * 1024
    const val MAX_ORIGINS = 3
    const val RAW_MAX_CHARS = 512
    const val MAX_CRAWL_PER_SOURCE = 20
    const val MAX_INGEST_PER_BATCH = 300
    const val MAX_ACTIONS = 50
    const val MAX_EXPOSURES = 600
    const val PREVIEW_TTL_MS = 7 * 24 * 3600_000L
    const val PREVIEW_FAIL_TTL_MS = 24 * 3600_000L
    const val MAX_PREVIEWS = 600
    const val TRANSLATION_TTL_MS = 7 * 24 * 3600_000L
    const val MAX_TRANSLATION_FILES = 120
    const val IMAGE_TTL_MS = 7 * 24 * 3600_000L
    const val MAX_IMAGE_FILES = 240
    const val SWEEP_INTERVAL_MS = 10 * 60 * 1000L
    const val CLOCK_SKEW_MS = 60 * 1000L
    const val MAX_TRANSLATE_CARDS = 15
    const val MAX_TRANSLATE_PREVIEWS = 12
}

/** 单条资源缓存的淘汰依据；pinned 为用户交互过的内容。 */
data class ResourceCacheEntry(
    val id: String,
    val updatedAt: Long,
    val accessedAt: Long,
    val bytes: Long,
    val pinned: Boolean = false,
)

/**
 * 资源流的纯逻辑：URL 规范化、内容指纹、摘要清洗、打分、同站限流、缓存淘汰。
 *
 * 不碰 Android、数据库、网络，所以 JVM 单测能直接跑。
 */
object ResourceLogic {
    private val TRACK = setOf(
        "fbclid", "gclid", "yclid", "igshid", "mc_cid", "mc_eid", "ref", "ref_src",
        "spm", "scm", "from", "share_token", "share_source", "utm_medium",
    )
    private const val HEX = "0123456789abcdef"

    /** 规范链接：补协议、去 www/默认端口、去跟踪参数、路径归一、query 排序。 */
    fun canonUrl(raw: String): String {
        var s = raw.trim()
        if (s.isEmpty()) return ""
        if (!s.contains("://")) s = "https://$s"
        return runCatching {
            val u = URI(s)
            var host = (u.host ?: "").lowercase(Locale.ROOT)
            if (host.isBlank()) {
                host = (u.rawAuthority ?: "").lowercase(Locale.ROOT)
                    .substringAfterLast('@').substringBefore(':')
            }
            if (host.startsWith("www.")) host = host.substring(4)
            if (host.isBlank()) return@runCatching ""
            var port = u.port
            if (port == 80 || port == 443) port = -1
            var path = (u.rawPath ?: "/").replace(Regex("/+"), "/").trimEnd('/')
            if (path.isEmpty()) path = "/"
            val q = queryPairs(u.rawQuery).filterNot { (k, _) ->
                val key = k.lowercase(Locale.ROOT)
                key.startsWith("utm_") || key in TRACK
            }.sortedWith(compareBy({ it.first }, { it.second }))
                .joinToString("&") { (k, v) -> "${enc(k)}=${enc(v)}" }
            buildString {
                append("https://").append(host)
                if (port > 0) append(':').append(port)
                append(if (path.startsWith("/")) path else "/$path")
                if (q.isNotEmpty()) append('?').append(q)
            }
        }.getOrElse { "" }
    }

    private fun queryPairs(raw: String?): List<Pair<String, String>> {
        if (raw.isNullOrBlank()) return emptyList()
        return raw.split('&').mapNotNull { seg ->
            if (seg.isBlank()) return@mapNotNull null
            val i = seg.indexOf('=')
            val k = if (i < 0) seg else seg.substring(0, i)
            val v = if (i < 0) "" else seg.substring(i + 1)
            dec(k) to dec(v)
        }
    }

    private fun dec(s: String): String = runCatching {
        URLDecoder.decode(s.replace("+", "%20"), "UTF-8")
    }.getOrDefault(s)

    private fun enc(s: String): String = URLEncoder.encode(s, "UTF-8")

    fun domainOf(canonical: String): String = WebLogic.domainOf(canonical)

    fun sha256(s: String): String {
        val b = MessageDigest.getInstance("SHA-256").digest(s.toByteArray(Charsets.UTF_8))
        val out = StringBuilder(b.size * 2)
        for (x in b) {
            val v = x.toInt() and 0xff
            out.append(HEX[v ushr 4]).append(HEX[v and 0x0f])
        }
        return out.toString()
    }

    /** 有摘要按「标题+摘要」跨站去重，没摘要退回规范链接。 */
    fun fingerprint(title: String, summary: String, canonical: String): String {
        val t = title.trim().lowercase(Locale.ROOT)
        val sm = summary.trim().lowercase(Locale.ROOT)
        return sha256(if (sm.isNotEmpty()) t + "\n" + sm.take(800) else canonical)
    }

    fun rid(fp: String): String = "r_" + fp.take(16)

    /**
     * 已爬库里有一批抖音条目把元数据 JSON 直接塞进了 summary。
     * 那种字符串不能原样摆到卡片上，这里翻成人能读的一行。
     */
    fun cleanSummary(s: String, limit: Int = 220): String {
        val t = s.trim()
        if (t.isEmpty()) return ""
        if (t.startsWith("{")) {
            val o = runCatching { JSONObject(t) }.getOrNull()
            if (o != null) {
                val bits = ArrayList<String>()
                o.optString("author").takeIf { it.isNotBlank() }?.let { bits.add("作者 $it") }
                if (o.has("digg")) bits.add("赞 ${o.optInt("digg")}")
                if (o.has("comment")) bits.add("评论 ${o.optInt("comment")}")
                if (o.optInt("images") > 0) bits.add("图 ${o.optInt("images")} 张")
                if (bits.isNotEmpty()) return bits.joinToString(" · ")
            }
        }
        val flat = t.replace(Regex("\\s+"), " ")
        return if (flat.length > limit) flat.take(limit) + "…" else flat
    }

    fun tagsOf(raw: String, extra: List<String> = emptyList()): List<String> {
        val out = LinkedHashSet<String>()
        (raw.split(Regex("[/、,，|]+")) + extra).forEach {
            val t = it.trim().take(24)
            if (t.isNotEmpty()) out.add(t)
        }
        return out.toList().take(8)
    }

    fun isoTs(ts: Double): String {
        if (ts <= 0.0) return ""
        return runCatching {
            SimpleDateFormat("yyyy-MM-dd HH:mm:ss", Locale.getDefault())
                .format(Date((ts * 1000.0).toLong()))
        }.getOrDefault("")
    }

    /** 与电脑侧同一套透明打分：兴趣 / 质量 / 新鲜 / 没刷过 / 探索 / 主题匹配 / 同站惩罚。 */
    fun score(
        interest: Double, quality: Double, fresh: Double, novel: Double,
        explore: Double, match: Double, domainPen: Double,
    ): Double = 0.35 * interest + 0.20 * quality + 0.20 * fresh + 0.15 * novel +
        0.10 * explore + 0.25 * match - domainPen

    /** 确定性探索，不靠随机数：同一个 session 每次打开顺序一致。 */
    fun exploreOf(id: String, session: String): Double =
        (sha256(id + session).take(4).toInt(16) % 100) / 100.0

    /** 同站最多 2 条，不够再从剩余里补，保证一屏不全是同一个站。 */
    fun <T> diverse(items: List<T>, limit: Int, domain: (T) -> String): List<T> {
        val picked = ArrayList<T>()
        val rest = ArrayList<T>()
        val per = HashMap<String, Int>()
        for (it in items) {
            val d = domain(it)
            val n = per[d] ?: 0
            if (n < 2) {
                per[d] = n + 1
                picked.add(it)
                if (picked.size >= limit) return picked
            } else rest.add(it)
        }
        for (it in rest) {
            if (picked.size >= limit) break
            picked.add(it)
        }
        return picked
    }

    /** 分页游标按已消费的候选窗口推进，避免同站限流跳过的条目在下一页重复出现。 */
    fun nextCursor(cursor: Int, rankedSize: Int, windowSize: Int): Int? {
        val next = cursor + windowSize
        return if (next < rankedSize) next else null
    }

    /** 一条缓存记录的展示字段，用于命中时的补写判定。 */
    data class CacheFields(
        val title: String = "", val summary: String = "",
        val image: String = "", val video: String = "",
    )

    /** 缓存命中时只补缺失字段；无需补写返回空表，调用方跳过写库。 */
    fun missingFields(existing: CacheFields, incoming: CacheFields): Map<String, String> {
        val out = LinkedHashMap<String, String>()
        if (existing.title.isBlank() && incoming.title.isNotBlank()) out["title"] = incoming.title
        if (existing.summary.isBlank() && incoming.summary.isNotBlank()) out["summary"] = incoming.summary
        if (existing.image.isBlank() && incoming.image.isNotBlank()) out["image"] = incoming.image
        if (existing.video.isBlank() && incoming.video.isNotBlank()) out["video"] = incoming.video
        return out
    }

    /** 估算一条缓存记录占用的字节数，用于容量上限。 */
    fun entryBytes(vararg parts: String?): Long =
        parts.sumOf { (it?.length ?: 0) * 2L }

    /**
     * 有界缓存淘汰：先清 TTL 过期，再按最近访问时间（LRU）满足条数与字节上限。
     * 用户赞/收藏/评论过的内容在容量淘汰时排到最后，但过期仍清。
     * 返回需要连同关联正文、缩略图、索引一起删除的 id。
     */
    fun evictCacheEntries(
        entries: List<ResourceCacheEntry>,
        now: Long,
        ttlMs: Long = ResourceCachePolicy.TTL_MS,
        maxEntries: Int = ResourceCachePolicy.MAX_ENTRIES,
        maxBytes: Long = ResourceCachePolicy.MAX_BYTES,
    ): List<String> {
        val doomed = ArrayList<String>()
        val live = ArrayList<ResourceCacheEntry>()
        for (e in entries) {
            // TTL 按内容更新时间算，LRU 按最近访问时间算，两者互不覆盖。
            if (now - e.updatedAt > ttlMs || e.updatedAt > now + ResourceCachePolicy.CLOCK_SKEW_MS) {
                doomed.add(e.id)
            } else {
                live.add(e)
            }
        }
        live.sortWith(
            compareBy<ResourceCacheEntry> { it.pinned }
                .thenBy { maxOf(it.updatedAt, it.accessedAt) }
                .thenBy { it.id },
        )
        var count = live.size
        var bytes = live.sumOf { it.bytes.coerceAtLeast(0) }
        for (e in live) {
            if (count <= maxEntries && bytes <= maxBytes) break
            doomed.add(e.id)
            count--
            bytes -= e.bytes.coerceAtLeast(0)
        }
        return doomed
    }

    private val TAG_ZH = mapOf(
        "article" to "文章", "video" to "视频", "paper" to "论文", "repo" to "代码仓库",
        "model" to "模型", "app" to "应用", "tool" to "工具", "image" to "图片",
        "story" to "帖子", "topic" to "主题", "work" to "作品", "series" to "系列",
        "author" to "作者", "music" to "音乐", "domain" to "站点", "owner" to "号主",
        "page" to "页面", "space" to "空间", "dataset" to "数据集",
        "github" to "GitHub", "awesome" to "开源清单", "清单" to "开源清单",
        "ai" to "人工智能", "technology" to "科技", "tech" to "科技",
        "science" to "科学", "programming" to "编程", "development" to "开发",
        "developer" to "开发者", "software" to "软件", "open source" to "开源",
        "machine learning" to "机器学习", "data" to "数据", "design" to "设计",
        "business" to "商业", "news" to "新闻", "world" to "国际",
        "health" to "健康", "security" to "安全", "privacy" to "隐私",
        "mobile" to "移动端", "android" to "安卓", "ios" to "苹果系统",
        "web" to "网页", "cloud" to "云计算", "startup" to "创业",
        "hardware" to "硬件", "gaming" to "游戏", "culture" to "文化",
        "podcast" to "播客", "research" to "研究", "tutorial" to "教程",
        "blog" to "博客", "frontpage" to "首页", "hn" to "黑客新闻",
        "subscription" to "订阅", "international" to "国际", "product" to "产品",
        "python" to "Python", "javascript" to "JavaScript", "rust" to "Rust",
        "go" to "Go", "java" to "Java", "kotlin" to "Kotlin", "c++" to "C++",
    )

    /** 常见英文分类标签转中文；未收录的专有名词保持原样。 */
    fun localizeTag(tag: String): String {
        val t = tag.trim()
        if (t.isEmpty()) return ""
        return TAG_ZH[t.lowercase(Locale.ROOT)] ?: t
    }

    fun localizeAction(action: String): String = when (action.lowercase(Locale.ROOT)) {
        "like" -> "点赞"
        "favorite" -> "收藏"
        "comment" -> "评论"
        "focus" -> "关注"
        else -> action
    }
}
