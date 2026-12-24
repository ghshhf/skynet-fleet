package app.skynet.tianwang.next

import android.content.ContentValues
import android.content.Context
import android.database.sqlite.SQLiteDatabase
import org.json.JSONArray
import org.json.JSONObject
import java.io.File
import java.security.MessageDigest
import java.util.Locale
import kotlin.math.exp

/**
 * 本机资源缓存库：有界 SQLite 缓存，按 TTL 与容量清理，并级联删除关联数据。
 *
 * 表结构与打分口径与电脑侧 fleet/resource_center.py 一致，保证共享时 id 收敛。
 */
object ResourceStore {
    private const val DB_NAME = "resources.db"
    private const val SEED = "resources_seed.db"
    private val gate = Any()

    @Volatile private var handle: SQLiteDatabase? = null

    private class Row(
        val id: String, val url: String, val title: String, val summary: String,
        val kind: String, val domain: String, val quality: Double,
        val publishedAt: Double, val createdAt: Double,
        val image: String, val video: String,
    )

    private class Ranked(val card: ResourceCard, val score: Double)

    private val SCHEMA = arrayOf(
        "CREATE TABLE IF NOT EXISTS sources (id TEXT PRIMARY KEY, name TEXT, kind TEXT DEFAULT '', config TEXT DEFAULT '{}', created_at REAL, last_seen REAL)",
        "CREATE TABLE IF NOT EXISTS resources (id TEXT PRIMARY KEY, canonical_url TEXT NOT NULL UNIQUE, fingerprint TEXT NOT NULL, title TEXT, summary TEXT, kind TEXT DEFAULT '', domain TEXT DEFAULT '', quality REAL DEFAULT 0.5, published_at REAL, created_at REAL, updated_at REAL, image TEXT DEFAULT '', video TEXT DEFAULT '', accessed_at REAL DEFAULT 0, bytes INTEGER DEFAULT 0)",
        "CREATE INDEX IF NOT EXISTS idx_res_fp ON resources(fingerprint)",
        "CREATE INDEX IF NOT EXISTS idx_res_domain ON resources(domain)",
        "CREATE INDEX IF NOT EXISTS idx_res_created ON resources(created_at)",
        "CREATE INDEX IF NOT EXISTS idx_res_accessed ON resources(accessed_at)",
        "CREATE TABLE IF NOT EXISTS origins (resource_id TEXT, source_id TEXT, external_id TEXT DEFAULT '', url TEXT, fetched_at REAL, raw TEXT, PRIMARY KEY (resource_id, source_id, external_id))",
        "CREATE TABLE IF NOT EXISTS tags (resource_id TEXT, tag TEXT, weight REAL DEFAULT 1.0, PRIMARY KEY (resource_id, tag))",
        "CREATE INDEX IF NOT EXISTS idx_tags_tag ON tags(tag)",
        "CREATE TABLE IF NOT EXISTS actions (id INTEGER PRIMARY KEY AUTOINCREMENT, resource_id TEXT, action TEXT, text TEXT DEFAULT '', created_at REAL)",
        "CREATE INDEX IF NOT EXISTS idx_actions_res ON actions(resource_id)",
        "CREATE TABLE IF NOT EXISTS exposures (resource_id TEXT, session_id TEXT, times INTEGER DEFAULT 0, clicked INTEGER DEFAULT 0, last_at REAL, PRIMARY KEY (resource_id, session_id))",
        "CREATE TABLE IF NOT EXISTS prefs (tag TEXT PRIMARY KEY, weight REAL DEFAULT 0, updated_at REAL)",
        "CREATE TABLE IF NOT EXISTS focus (tag TEXT PRIMARY KEY, created_at REAL)",
        "CREATE TABLE IF NOT EXISTS meta (k TEXT PRIMARY KEY, v TEXT)",
        "CREATE TABLE IF NOT EXISTS previews (url TEXT PRIMARY KEY, title TEXT DEFAULT '', description TEXT DEFAULT '', image TEXT DEFAULT '', icon TEXT DEFAULT '', site TEXT DEFAULT '', fetched_at REAL, failed INTEGER DEFAULT 0)",
    )

    fun open(): SQLiteDatabase {
        synchronized(gate) {
            handle?.let { return it }
            val ctx: Context = App.ctx
            val f = ctx.getDatabasePath(DB_NAME)
            f.parentFile?.mkdirs()
            if (!f.exists() || f.length() < 4096) copySeed(ctx, f)
            val d = SQLiteDatabase.openDatabase(f.absolutePath, null, SQLiteDatabase.OPEN_READWRITE)
            for (sql in SCHEMA) d.execSQL(sql)
            // 老库缺列时补齐，避免 SELECT 报 no such column。
            ensureColumn(d, "resources", "image", "TEXT DEFAULT ''")
            ensureColumn(d, "resources", "video", "TEXT DEFAULT ''")
            ensureColumn(d, "resources", "accessed_at", "REAL DEFAULT 0")
            ensureColumn(d, "resources", "bytes", "INTEGER DEFAULT 0")
            handle = d
            return d
        }
    }

    /** assets 是压缩的，不能直接 openDatabase，先流式落到私有目录再打开。 */
    private fun copySeed(ctx: Context, target: File) {
        val tmp = File(target.parentFile, "resources_seed.tmp")
        try {
            ctx.assets.open(SEED).use { input ->
                tmp.outputStream().buffered().use { out -> input.copyTo(out, 64 * 1024) }
            }
            if (target.exists()) target.delete()
            if (!tmp.renameTo(target)) {
                tmp.copyTo(target, overwrite = true)
                tmp.delete()
            }
        } finally {
            if (tmp.exists()) tmp.delete()
        }
    }

    // ---------------------------------------------------------------- 信息流

    fun feed(
        topic: String, cursor: Int, session: String, limit: Int = 20, mine: String = "",
        recordExposure: Boolean = true,
    ): ResourceFeed {
        val d = open()
        sweep(false)
        val now = System.currentTimeMillis() / 1000.0
        val conds = ArrayList<String>()
        val args = ArrayList<String>()
        if (topic.isNotBlank()) {
            conds.add("(r.title LIKE ? OR r.summary LIKE ? OR EXISTS(" +
                "SELECT 1 FROM tags t WHERE t.resource_id=r.id AND t.tag LIKE ?))")
            val like = "%$topic%"
            args.add(like); args.add(like); args.add(like)
        }
        if (mine == "favorite" || mine == "like") {
            conds.add("EXISTS(SELECT 1 FROM actions a WHERE a.resource_id=r.id AND a.action=?)")
            args.add(mine)
        }
        val where = if (conds.isEmpty()) "" else "WHERE " + conds.joinToString(" AND ")
        val rows = ArrayList<Row>()
        d.rawQuery(
            "SELECT r.id,r.canonical_url,r.title,r.summary,r.kind,r.domain,r.quality," +
                "r.published_at,r.created_at,r.image,r.video FROM resources r $where " +
                "ORDER BY r.created_at DESC LIMIT 500",
            args.toTypedArray(),
        ).use { c ->
            while (c.moveToNext()) {
                rows.add(
                    Row(
                        c.getString(0), c.getString(1) ?: "", c.getString(2) ?: "",
                        c.getString(3) ?: "", c.getString(4) ?: "", c.getString(5) ?: "",
                        c.getDouble(6), c.getDouble(7), c.getDouble(8),
                        c.getString(9) ?: "", c.getString(10) ?: "",
                    )
                )
            }
        }
        if (rows.isEmpty()) return ResourceFeed(emptyList(), null, 0)

        val tagMap = HashMap<String, MutableList<String>>()
        for (chunk in rows.map { it.id }.chunked(400)) {
            val ph = chunk.joinToString(",") { "?" }
            d.rawQuery("SELECT resource_id,tag FROM tags WHERE resource_id IN ($ph)",
                chunk.toTypedArray()).use { c ->
                while (c.moveToNext()) {
                    tagMap.getOrPut(c.getString(0)) { ArrayList() }.add(c.getString(1))
                }
            }
        }
        val prefs = HashMap<String, Double>()
        d.rawQuery("SELECT tag,weight FROM prefs", null).use { c ->
            while (c.moveToNext()) prefs[c.getString(0)] = c.getDouble(1)
        }
        val expTimes = HashMap<String, Int>()
        d.rawQuery("SELECT resource_id,times FROM exposures WHERE session_id=?",
            arrayOf(session)).use { c ->
            while (c.moveToNext()) expTimes[c.getString(0)] = c.getInt(1)
        }
        // 同站看得越多越往后压
        val domSeen = HashMap<String, Int>()
        for (r in rows) {
            val t = expTimes[r.id] ?: 0
            if (t > 0 && r.domain.isNotBlank()) {
                domSeen[r.domain] = (domSeen[r.domain] ?: 0) + maxOf(1, t)
            }
        }

        val ranked = ArrayList<Ranked>(rows.size)
        for (r in rows) {
            val rt: List<String> = tagMap[r.id] ?: emptyList()
            var pref = 0.0
            for (t in rt) pref += prefs[t] ?: 0.0
            val interest = (pref / 3.0).coerceIn(0.0, 1.0)
            val ts = when {
                r.publishedAt > 0.0 -> r.publishedAt
                r.createdAt > 0.0 -> r.createdAt
                else -> now
            }
            val ageDays = ((now - ts) / 86400.0).coerceAtLeast(0.0)
            val fresh = exp(-ageDays / 14.0)
            val times = expTimes[r.id] ?: 0
            val novel = 1.0 / (1.0 + times)
            val match = if (topic.isNotBlank() &&
                (r.title.contains(topic, true) || r.summary.contains(topic, true) ||
                    rt.any { it.contains(topic, true) })) 1.0 else 0.0
            val explore = ResourceLogic.exploreOf(r.id, session)
            val domainPen = (0.12 * (domSeen[r.domain] ?: 0)).coerceAtMost(0.36)
            val sc = ResourceLogic.score(interest, r.quality, fresh, novel, explore, match, domainPen)
            val why = ArrayList<String>()
            if (interest > 0) why.add("兴趣 +%.2f".format(0.35 * interest))
            if (match > 0) why.add("主题匹配")
            if (times == 0) why.add("没刷过")
            if (fresh > 0.8) why.add("新鲜")
            if (domainPen > 0) why.add("同站已多看")
            ranked.add(
                Ranked(
                    ResourceCard(
                        id = r.id,
                        title = r.title.ifBlank { r.domain },
                        summary = ResourceLogic.cleanSummary(r.summary),
                        url = r.url,
                        domain = r.domain,
                        kind = r.kind,
                        tags = rt,
                        score = Math.round(sc * 10000.0) / 10000.0,
                        why = why.take(2).joinToString(" · ").ifBlank { "随机看看" },
                        at = ResourceLogic.isoTs(ts),
                        liked = false, faved = false, comments = 0,
                        image = r.image, video = r.video,
                    ),
                    sc,
                )
            )
        }
        ranked.sortWith(compareByDescending<Ranked> { it.score }.thenBy { it.card.id })

        val window = if (cursor < ranked.size) {
            ranked.subList(cursor, minOf(ranked.size, cursor + limit * 2)).toList()
        } else emptyList()
        val page = ResourceLogic.diverse(window, limit) { it.card.domain }
        if (page.isEmpty()) return ResourceFeed(emptyList(), null, ranked.size)

        val marks = HashMap<String, MutableMap<String, Int>>()
        for (chunk in page.map { it.card.id }.chunked(400)) {
            val ph = chunk.joinToString(",") { "?" }
            d.rawQuery(
                "SELECT resource_id,action,COUNT(*) FROM actions WHERE resource_id IN ($ph) " +
                    "GROUP BY resource_id,action", chunk.toTypedArray(),
            ).use { c ->
                while (c.moveToNext()) {
                    marks.getOrPut(c.getString(0)) { HashMap() }[c.getString(1)] = c.getInt(2)
                }
            }
        }
        val cards = page.map {
            val m: Map<String, Int> = marks[it.card.id] ?: emptyMap()
            it.card.copy(
                liked = m.containsKey("like"),
                faved = m.containsKey("favorite"),
                comments = m["comment"] ?: 0,
            )
        }
        // 展示命中即刷新 LRU 时间戳；曝光单独记账，两者不混。
        for (c in cards) {
            d.execSQL("UPDATE resources SET accessed_at=? WHERE id=?", arrayOf<Any>(now, c.id))
        }
        // 预热器取同一批 URL 时不能写曝光：写了会把首页这 20 条按「已看过」压后，
        // 页面真正打开时拿到的就是另一批，预热全白做。
        if (recordExposure) for (c in cards) {
            val cv = ContentValues().apply {
                put("times", (expTimes[c.id] ?: 0) + 1)
                put("clicked", 0)
                put("last_at", now)
            }
            val n = d.update("exposures", cv, "resource_id=? AND session_id=?",
                arrayOf(c.id, session))
            if (n == 0) {
                val ins = ContentValues().apply {
                    put("resource_id", c.id); put("session_id", session)
                    put("times", 1); put("clicked", 0); put("last_at", now)
                }
                d.insert("exposures", null, ins)
            }
        }
        val next = ResourceLogic.nextCursor(cursor, ranked.size, window.size)
        return ResourceFeed(cards, next, ranked.size)
    }

    // ---------------------------------------------------------------- 详情 / 行为

    fun detail(id: String): ResourceDetail {
        val d = open()
        d.execSQL("UPDATE resources SET accessed_at=? WHERE id=?",
            arrayOf<Any>(System.currentTimeMillis() / 1000.0, id))
        val acts = actionRows(d, id)
        var card: ResourceCard? = null
        d.rawQuery(
            "SELECT id,canonical_url,title,summary,kind,domain,quality,published_at,created_at," +
                "image,video FROM resources WHERE id=?", arrayOf(id),
        ).use { c ->
            if (c.moveToFirst()) {
                val ts = if (c.getDouble(7) > 0.0) c.getDouble(7) else c.getDouble(8)
                val tags = ArrayList<String>()
                d.rawQuery("SELECT tag FROM tags WHERE resource_id=?", arrayOf(id)).use { t ->
                    while (t.moveToNext()) tags.add(t.getString(0))
                }
                card = ResourceCard(
                    id = c.getString(0),
                    title = (c.getString(2) ?: "").ifBlank { c.getString(5) ?: "" },
                    summary = ResourceLogic.cleanSummary(c.getString(3) ?: ""),
                    url = c.getString(1) ?: "",
                    domain = c.getString(5) ?: "",
                    kind = c.getString(4) ?: "",
                    tags = tags,
                    score = c.getDouble(6),
                    why = "",
                    at = ResourceLogic.isoTs(ts),
                    liked = acts.any { it.action == "like" },
                    faved = acts.any { it.action == "favorite" },
                    comments = acts.count { it.action == "comment" },
                    image = c.getString(9) ?: "", video = c.getString(10) ?: "",
                )
            }
        }
        val base = card ?: throw IllegalArgumentException("没有这条资源：$id")
        val origins = ArrayList<ResourceOrigin>()
        d.rawQuery(
            "SELECT source_id,url,external_id,fetched_at FROM origins WHERE resource_id=? LIMIT 20",
            arrayOf(id),
        ).use { c ->
            while (c.moveToNext()) {
                origins.add(
                    ResourceOrigin(
                        c.getString(0), c.getString(1) ?: "", c.getString(2) ?: "",
                        ResourceLogic.isoTs(c.getDouble(3)),
                    )
                )
            }
        }
        return ResourceDetail(base, origins, acts)
    }

    private fun actionRows(d: SQLiteDatabase, id: String): List<ResourceAction> {
        val out = ArrayList<ResourceAction>()
        d.rawQuery(
            "SELECT action,text,created_at FROM actions WHERE resource_id=? ORDER BY id DESC LIMIT 50",
            arrayOf(id),
        ).use { c ->
            while (c.moveToNext()) {
                out.add(ResourceAction(c.getString(0), c.getString(1) ?: "",
                    ResourceLogic.isoTs(c.getDouble(2))))
            }
        }
        return out
    }

    fun act(id: String, action: String, text: String = ""): JSONObject {
        val d = open()
        val a = action.trim().lowercase(Locale.ROOT)
        val t = text.trim().take(500)
        val now = System.currentTimeMillis() / 1000.0
        if (a == "focus") {
            val tag = t.take(24)
            if (tag.isEmpty()) return JSONObject().put("ok", false).put("err", "关注主题不能为空")
            val removed = d.delete("focus", "tag=?", arrayOf(tag))
            val added = removed == 0
            if (added) {
                val cv = ContentValues().apply { put("tag", tag); put("created_at", now) }
                d.insert("focus", null, cv)
            }
            return JSONObject().put("ok", true).put("action", "focus")
                .put("added", added).put("focus", focusArray(d))
        }
        if (a != "like" && a != "favorite" && a != "comment") {
            return JSONObject().put("ok", false).put("err", "不支持的操作：$a")
        }
        if (a == "comment" && t.isEmpty()) {
            return JSONObject().put("ok", false).put("err", "评论不能为空")
        }
        val exists = d.rawQuery("SELECT 1 FROM resources WHERE id=?", arrayOf(id))
            .use { it.moveToFirst() }
        if (!exists) return JSONObject().put("ok", false).put("err", "没有这条资源：$id")
        // 再点一次就取消：赞/收藏是开关，不是一次性写入。
        if (a == "like" || a == "favorite") {
            val old = d.rawQuery(
                "SELECT id FROM actions WHERE resource_id=? AND action=? LIMIT 1",
                arrayOf(id, a),
            ).use { if (it.moveToFirst()) it.getLong(0) else -1L }
            if (old >= 0L) {
                d.delete("actions", "id=?", arrayOf(old.toString()))
                // 撤掉这次行为加过的兴趣权重，别让取消过的赞继续影响排序
                val back = if (a == "like") 1.0 else 2.0
                d.rawQuery("SELECT tag FROM tags WHERE resource_id=?", arrayOf(id)).use { c ->
                    while (c.moveToNext()) {
                        d.execSQL("UPDATE prefs SET weight=MAX(weight-?, 0), updated_at=? WHERE tag=?",
                            arrayOf<Any>(back, now, c.getString(0)))
                    }
                }
                return JSONObject().put("ok", true).put("removed", true)
                    .put("active", false).put("id", id).put("action", a)
            }
        }
        val cv = ContentValues().apply {
            put("resource_id", id); put("action", a); put("text", t); put("created_at", now)
        }
        d.insert("actions", null, cv)
        val gain = when (a) { "like" -> 1.0; "favorite" -> 2.0; else -> 0.5 }
        // minSdk 28 的 SQLite 不支持 UPSERT，用「先累加、没有再插」两步。
        d.rawQuery("SELECT tag FROM tags WHERE resource_id=?", arrayOf(id)).use { c ->
            while (c.moveToNext()) {
                val tag = c.getString(0)
                d.execSQL("UPDATE prefs SET weight=weight+?, updated_at=? WHERE tag=?",
                    arrayOf<Any>(gain, now, tag))
                val ins = ContentValues().apply {
                    put("tag", tag); put("weight", gain); put("updated_at", now)
                }
                d.insertWithOnConflict("prefs", null, ins, SQLiteDatabase.CONFLICT_IGNORE)
            }
        }
        d.execSQL("UPDATE exposures SET clicked=1 WHERE resource_id=?", arrayOf<Any>(id))
        return JSONObject().put("ok", true).put("removed", false)
            .put("active", true).put("id", id).put("action", a)
    }

    fun focus(): List<String> {
        val d = open()
        val out = ArrayList<String>()
        d.rawQuery("SELECT tag FROM focus ORDER BY created_at DESC", null).use { c ->
            while (c.moveToNext()) out.add(c.getString(0))
        }
        return out
    }

    private fun focusArray(d: SQLiteDatabase): JSONArray {
        val a = JSONArray()
        d.rawQuery("SELECT tag FROM focus ORDER BY created_at DESC", null).use { c ->
            while (c.moveToNext()) a.put(c.getString(0))
        }
        return a
    }

    fun stats(): JSONObject {
        val d = open()
        fun one(sql: String): Int = d.rawQuery(sql, null).use {
            if (it.moveToFirst()) it.getInt(0) else 0
        }
        val prefs = JSONArray()
        d.rawQuery("SELECT tag,weight FROM prefs ORDER BY weight DESC LIMIT 10", null).use { c ->
            while (c.moveToNext()) {
                prefs.put(JSONObject().put("tag", c.getString(0)).put("weight", c.getDouble(1)))
            }
        }
        return JSONObject().put("ok", true)
            .put("resources", one("SELECT COUNT(*) FROM resources"))
            .put("sources", one("SELECT COUNT(*) FROM sources"))
            .put("origins", one("SELECT COUNT(*) FROM origins"))
            .put("actions", one("SELECT COUNT(*) FROM actions"))
            .put("tags", one("SELECT COUNT(DISTINCT tag) FROM tags"))
            .put("prefs", prefs)
            .put("focus", focusArray(d))
    }

    // ---------------------------------------------------------------- 入库 / 去重

    /** 把一批标准资源写进有界缓存：规范链接 + 内容指纹去重，命中不重复写入。 */
    fun ingest(sourceId: String, items: JSONArray, sourceName: String = "",
               sourceKind: String = "crawler"): JSONObject {
        val d = open()
        val nowMs = System.currentTimeMillis()
        val now = nowMs / 1000.0
        val cap = minOf(items.length(), ResourceCachePolicy.MAX_INGEST_PER_BATCH)
        var new = 0
        var merged = 0
        var hit = 0
        var skipped = 0
        d.beginTransaction()
        try {
            upsertSource(d, sourceId, sourceName, sourceKind, now)
            for (i in 0 until cap) {
                val it = items.optJSONObject(i)
                if (it == null) { skipped++; continue }
                val rawUrl = it.optString("url").trim()
                if (rawUrl.isBlank()) { skipped++; continue }
                val canonical = ResourceLogic.canonUrl(rawUrl)
                if (canonical.isBlank()) { skipped++; continue }
                val domain = ResourceLogic.domainOf(canonical)
                val title = it.optString("title").trim().ifBlank { domain }
                val summary = it.optString("summary").ifBlank { it.optString("desc") }.trim()
                val kind = it.optString("kind").ifBlank { it.optString("type") }.ifBlank { "article" }
                val quality = it.optDouble("quality", 0.5)
                val image = it.optString("image").ifBlank { it.optString("img") }.trim()
                val video = it.optString("video").ifBlank { it.optString("vid") }.trim()
                val fp = ResourceLogic.fingerprint(title, summary, canonical)
                val raw = it.toString().take(ResourceCachePolicy.RAW_MAX_CHARS)
                val existing = d.rawQuery(
                    "SELECT id,title,summary,image,video FROM resources " +
                        "WHERE canonical_url=? OR fingerprint=? LIMIT 1",
                    arrayOf(canonical, fp),
                ).use { c ->
                    if (c.moveToFirst()) arrayOf(
                        c.getString(0), c.getString(1) ?: "", c.getString(2) ?: "",
                        c.getString(3) ?: "", c.getString(4) ?: "",
                    ) else null
                }
                val rid: String
                if (existing != null) {
                    rid = existing[0]
                    val fills = ResourceLogic.missingFields(
                        ResourceLogic.CacheFields(existing[1], existing[2], existing[3], existing[4]),
                        ResourceLogic.CacheFields(title, summary, image, video),
                    )
                    if (fills.isEmpty()) {
                        hit++
                    } else {
                        val set = fills.keys.joinToString(", ") { "$it=?" }
                        d.execSQL("UPDATE resources SET updated_at=?, $set WHERE id=?",
                            (listOf<Any>(now) + fills.values + listOf(rid)).toTypedArray())
                        d.execSQL("UPDATE resources SET bytes=? WHERE id=?",
                            arrayOf<Any>(ResourceLogic.entryBytes(
                                fills["title"] ?: existing[1],
                                fills["summary"] ?: existing[2],
                                fills["image"] ?: existing[3],
                                fills["video"] ?: existing[4],
                            ), rid))
                        merged++
                    }
                } else {
                    rid = ResourceLogic.rid(fp)
                    val cv = ContentValues().apply {
                        put("id", rid); put("canonical_url", canonical); put("fingerprint", fp)
                        put("title", title); put("summary", summary); put("kind", kind)
                        put("domain", domain); put("quality", quality)
                        put("image", image); put("video", video)
                        put("published_at", it.optDouble("published_at", 0.0))
                        put("created_at", now); put("updated_at", now); put("accessed_at", now)
                        put("bytes", ResourceLogic.entryBytes(title, summary, image, video))
                    }
                    if (d.insertWithOnConflict("resources", null, cv,
                            SQLiteDatabase.CONFLICT_IGNORE) < 0) {
                        skipped++; continue
                    }
                    new++
                }
                val ext = it.optString("id").ifBlank { it.optString("external_id") }
                    .ifBlank { canonical }.take(200)
                val lastOrigin = d.rawQuery(
                    "SELECT fetched_at,raw FROM origins " +
                        "WHERE resource_id=? AND source_id=? AND external_id=?",
                    arrayOf(rid, sourceId, ext),
                ).use { c -> if (c.moveToFirst()) c.getDouble(0) to (c.getString(1) ?: "") else null }
                val originFresh = lastOrigin != null &&
                    now - lastOrigin.first < ResourceCachePolicy.TTL_MS / 1000.0 &&
                    lastOrigin.second == raw
                if (!originFresh) {
                    val ocv = ContentValues().apply {
                        put("resource_id", rid); put("source_id", sourceId)
                        put("external_id", ext); put("url", canonical)
                        put("fetched_at", now); put("raw", raw)
                    }
                    d.insertWithOnConflict("origins", null, ocv, SQLiteDatabase.CONFLICT_REPLACE)
                }
                trimOrigins(d, rid)

                val tagList = ArrayList<String>()
                val arr = it.optJSONArray("tags")
                if (arr != null) {
                    for (t in 0 until arr.length()) {
                        arr.optString(t).takeIf { it.isNotBlank() }?.let { tagList.add(it) }
                    }
                } else {
                    tagList.addAll(ResourceLogic.tagsOf(it.optString("category")))
                }
                val existingTags = HashSet<String>()
                d.rawQuery("SELECT tag FROM tags WHERE resource_id=?", arrayOf(rid)).use { c ->
                    while (c.moveToNext()) existingTags.add(c.getString(0))
                }
                val seenTags = HashSet<String>()
                for (rawTag in tagList) {
                    val tag = ResourceLogic.localizeTag(rawTag).trim().take(24)
                    if (tag.isEmpty() || !seenTags.add(tag) || !existingTags.add(tag)) continue
                    val tcv = ContentValues().apply {
                        put("resource_id", rid); put("tag", tag); put("weight", 1.0)
                    }
                    d.insertWithOnConflict("tags", null, tcv, SQLiteDatabase.CONFLICT_IGNORE)
                }
            }
            d.setTransactionSuccessful()
        } finally {
            d.endTransaction()
        }
        val evicted = sweep(false)
        return JSONObject().put("ok", true).put("new", new).put("merged", merged)
            .put("hit", hit).put("skipped", skipped).put("total", new + merged)
            .put("evicted", evicted)
    }

    private fun trimOrigins(d: SQLiteDatabase, rid: String) {
        val rows = ArrayList<Long>()
        d.rawQuery("SELECT rowid FROM origins WHERE resource_id=? ORDER BY fetched_at DESC",
            arrayOf(rid)).use { c ->
            while (c.moveToNext()) rows.add(c.getLong(0))
        }
        for (rowid in rows.drop(ResourceCachePolicy.MAX_ORIGINS)) {
            d.delete("origins", "rowid=?", arrayOf(rowid.toString()))
        }
    }

    private fun upsertSource(d: SQLiteDatabase, sid: String, name: String, kind: String,
                             now: Double) {
        val label = name.ifBlank { sid }
        val fresh = d.rawQuery("SELECT name,last_seen FROM sources WHERE id=?", arrayOf(sid))
            .use { c ->
                c.moveToFirst() && c.getString(0) == label &&
                    now - c.getDouble(1) < ResourceCachePolicy.TTL_MS / 1000.0
            }
        if (fresh) return
        val up = ContentValues().apply {
            put("last_seen", now)
            put("name", label)
        }
        val n = d.update("sources", up, "id=?", arrayOf(sid))
        if (n == 0) {
            val cv = ContentValues().apply {
                put("id", sid); put("name", label); put("kind", kind)
                put("config", "{}"); put("created_at", now); put("last_seen", now)
            }
            d.insertWithOnConflict("sources", null, cv, SQLiteDatabase.CONFLICT_IGNORE)
        }
    }

    /** 随包成果的落地情况；首次启动复制失败时这里会是 0，界面能直接看出来。 */
    fun seedStatus(): JSONObject {
        val d = open()
        val n = d.rawQuery("SELECT COUNT(*) FROM resources", null).use {
            if (it.moveToFirst()) it.getInt(0) else 0
        }
        return JSONObject().put("ok", true).put("scanned", n)
            .put("new", 0).put("merged", n)
    }

    /** 老 seed 库缺列时补齐，避免 SELECT 报 no such column（minSdk 28 SQLite 支持 ALTER）。 */
    private fun ensureColumn(d: SQLiteDatabase, table: String, col: String, def: String) {
        val has = d.rawQuery("PRAGMA table_info($table)", null).use { c ->
            var found = false
            while (c.moveToNext()) { if (c.getString(1) == col) { found = true; break } }
            found
        }
        if (!has) runCatching { d.execSQL("ALTER TABLE $table ADD COLUMN $col $def") }
    }

    /** 自动抓取节流：半小时一次，不反复吃流量，也不做后台定时任务。 */
    fun crawlDue(): Boolean {
        val d = open()
        val last = d.rawQuery("SELECT v FROM meta WHERE k='last_crawl'", null).use {
            if (it.moveToFirst()) it.getString(0).toLongOrNull() ?: 0L else 0L
        }
        return System.currentTimeMillis() - last > 30 * 60 * 1000L
    }

    fun markCrawl() {
        val d = open()
        val cv = ContentValues().apply {
            put("k", "last_crawl"); put("v", System.currentTimeMillis().toString())
        }
        d.insertWithOnConflict("meta", null, cv, SQLiteDatabase.CONFLICT_REPLACE)
    }

    /** 按 TTL 与容量清理缓存，级联删除来源、标签、行为、曝光、预览与磁盘缩略图/译文。 */
    fun sweep(force: Boolean = false): Int {
        val d = open()
        val nowMs = System.currentTimeMillis()
        if (!force) {
            val last = d.rawQuery("SELECT v FROM meta WHERE k='last_sweep'", null).use {
                if (it.moveToFirst()) it.getString(0).toLongOrNull() ?: 0L else 0L
            }
            if (nowMs - last < ResourceCachePolicy.SWEEP_INTERVAL_MS) return 0
        }
        val pinned = HashSet<String>()
        d.rawQuery("SELECT DISTINCT resource_id FROM actions", null).use { c ->
            while (c.moveToNext()) pinned.add(c.getString(0))
        }
        val entries = ArrayList<ResourceCacheEntry>()
        d.rawQuery("SELECT id,title,summary,image,video,updated_at,accessed_at FROM resources", null)
            .use { c ->
                while (c.moveToNext()) {
                    val id = c.getString(0)
                    val title = c.getString(1) ?: ""
                    val summary = c.getString(2) ?: ""
                    val image = c.getString(3) ?: ""
                    val video = c.getString(4) ?: ""
                    entries.add(
                        ResourceCacheEntry(
                            id = id,
                            updatedAt = (c.getDouble(5) * 1000.0).toLong(),
                            accessedAt = (c.getDouble(6) * 1000.0).toLong(),
                            bytes = ResourceLogic.entryBytes(title, summary, image, video),
                            pinned = pinned.contains(id),
                        )
                    )
                }
            }
        val doomed = ResourceLogic.evictCacheEntries(entries, nowMs)
        val diskUrls = HashSet<String>()
        val previewDoomed = ArrayList<String>()
        val nowSec = nowMs / 1000.0
        val ttlSec = ResourceCachePolicy.PREVIEW_TTL_MS / 1000.0
        val failSec = ResourceCachePolicy.PREVIEW_FAIL_TTL_MS / 1000.0
        d.beginTransaction()
        try {
            for (id in doomed) {
                d.rawQuery("SELECT canonical_url,image,video FROM resources WHERE id=?", arrayOf(id))
                    .use { c ->
                        if (c.moveToFirst()) {
                            listOf(c.getString(0), c.getString(1), c.getString(2))
                                .filterNotNull().filter { it.isNotBlank() }.forEach {
                                    diskUrls.add(it); previewDoomed.add(it)
                                }
                        }
                    }
                d.delete("resources", "id=?", arrayOf(id))
                d.delete("origins", "resource_id=?", arrayOf(id))
                d.delete("tags", "resource_id=?", arrayOf(id))
                d.delete("actions", "resource_id=?", arrayOf(id))
                d.delete("exposures", "resource_id=?", arrayOf(id))
            }
            val previews = ArrayList<Triple<String, Double, Boolean>>()
            d.rawQuery("SELECT url,fetched_at,failed FROM previews", null).use { c ->
                while (c.moveToNext()) {
                    previews.add(Triple(c.getString(0), c.getDouble(1), c.getInt(2) != 0))
                }
            }
            val livePreviews = previews.filter { (_, at, failed) ->
                nowSec - at <= if (failed) failSec else ttlSec
            }.sortedBy { it.second }
            previewDoomed.addAll(previews.filterNot { livePreviews.contains(it) }.map { it.first })
            val excess = livePreviews.size - ResourceCachePolicy.MAX_PREVIEWS
            if (excess > 0) previewDoomed.addAll(livePreviews.take(excess).map { it.first })
            for (chunk in previewDoomed.distinct().chunked(400)) {
                val ph = chunk.joinToString(",") { "?" }
                d.delete("previews", "url IN ($ph)", chunk.toTypedArray())
            }
            val heavy = ArrayList<String>()
            d.rawQuery("SELECT resource_id FROM actions GROUP BY resource_id HAVING COUNT(*)>?",
                arrayOf(ResourceCachePolicy.MAX_ACTIONS.toString())).use { c ->
                while (c.moveToNext()) heavy.add(c.getString(0))
            }
            for (rid in heavy) {
                d.execSQL("DELETE FROM actions WHERE resource_id=? AND id NOT IN " +
                    "(SELECT id FROM actions WHERE resource_id=? ORDER BY id DESC LIMIT ?)",
                    arrayOf<Any>(rid, rid, ResourceCachePolicy.MAX_ACTIONS))
            }
            d.delete("exposures", "last_at<?", arrayOf((nowSec - ttlSec).toString()))
            val expCount = d.rawQuery("SELECT COUNT(*) FROM exposures", null).use {
                if (it.moveToFirst()) it.getInt(0) else 0
            }
            val expExcess = expCount - ResourceCachePolicy.MAX_EXPOSURES
            if (expExcess > 0) {
                d.execSQL("DELETE FROM exposures WHERE rowid IN " +
                    "(SELECT rowid FROM exposures ORDER BY last_at ASC LIMIT ?)",
                    arrayOf<Any>(expExcess))
            }
            val cv = ContentValues().apply { put("k", "last_sweep"); put("v", nowMs.toString()) }
            d.insertWithOnConflict("meta", null, cv, SQLiteDatabase.CONFLICT_REPLACE)
            d.setTransactionSuccessful()
        } finally {
            d.endTransaction()
        }
        diskUrls.addAll(previewDoomed)
        ResourceCacheFiles.evict(diskUrls)
        ResourceCacheFiles.sweepImages(nowMs)
        ArticleTranslator.sweepCache(nowMs)
        return doomed.size
    }
}

/** 与缓存记录关联的磁盘缩略图与译文文件；键与 ImageCache / ArticleTranslator 一致。 */
internal object ResourceCacheFiles {
    private fun key(url: String): String {
        val d = MessageDigest.getInstance("SHA-1").digest(url.toByteArray(Charsets.UTF_8))
        return d.joinToString("") { "%02x".format(it) }
    }

    fun evict(urls: Collection<String>) {
        if (urls.isEmpty()) return
        val images = File(App.ctx.cacheDir, "preview_img")
        val trans = File(App.ctx.cacheDir, "trans")
        for (u in urls) {
            val k = key(u)
            runCatching { File(images, "$k.bin").delete() }
            runCatching { File(trans, "$k.json").delete() }
        }
    }

    fun sweepImages(now: Long = System.currentTimeMillis()) {
        val dir = File(App.ctx.cacheDir, "preview_img")
        val files = dir.listFiles()?.toList().orEmpty()
        val expired = files.filter { now - it.lastModified() > ResourceCachePolicy.IMAGE_TTL_MS }
        expired.forEach { runCatching { it.delete() } }
        val live = (files - expired.toSet()).sortedBy { it.lastModified() }
        val excess = live.size - ResourceCachePolicy.MAX_IMAGE_FILES
        if (excess > 0) live.take(excess).forEach { runCatching { it.delete() } }
    }
}
