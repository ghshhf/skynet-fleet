package app.skynet.tianwang.next

import org.junit.Assert.assertEquals
import org.junit.Assert.assertFalse
import org.junit.Assert.assertTrue
import org.junit.Test

/** 翻译按钮相关纯逻辑：自动判定、脚本自洽。不碰网络、不碰 Android。 */
class TranslateLogicTest {

    @Test
    fun englishPageAutoTranslates() {
        val en = listOf(
            "A practical guide to building fast applications on modern hardware",
            "The team announced a new release with better memory management",
            "Readers can download the source code from the public repository",
        )
        assertTrue(ArticleTranslator.isEnglish(en))
    }

    @Test
    fun chineseAndShortSamplesAreNotAutoTranslated() {
        val zh = listOf(
            "这是一篇关于本地模型部署的技术文章，介绍了常用工具与配置方法",
            "第二段内容继续说明推理速度优化的若干经验与注意事项",
        )
        assertFalse(ArticleTranslator.isEnglish(zh))
        assertFalse(ArticleTranslator.isEnglish(listOf("Hi")))
        assertFalse(ArticleTranslator.isEnglish(emptyList()))
    }

    @Test
    fun collectScriptInjectsAndCollectsInOneCall() {
        val inject = ArticleTranslator.injectScript()
        val collect = ArticleTranslator.collectScript()
        assertTrue(inject.contains("window.__twApply"))
        assertTrue(inject.contains("window.__twRestore"))
        assertTrue(inject.contains("window.__twCollect=function"))
        // 注入与收集合成一次调用，避免「注入还没跑完就收集」的竞态
        assertTrue(collect.startsWith(inject))
        assertTrue(collect.trimEnd().endsWith("window.__twCollect();"))
        assertEquals(1, collect.split("window.__twCollect();").size - 1)
    }

    @Test
    fun manualClickIsNotBlockedByAutoDecision() {
        // 手动路径不做语言判定：中文页面点「中文」同样该真的去翻一次。
        // 这里锁住判定的边界，防止以后又把 isEnglish 写成手动按钮的前置闸门。
        val mixed = listOf(
            "Mixed 中英 content with enough latin letters to pass the threshold here",
        )
        assertTrue(ArticleTranslator.isEnglish(mixed))
        val zh = List(6) { "中文内容占据绝大多数，只有少量 latin 词汇" }
        assertFalse(ArticleTranslator.isEnglish(zh))
    }

    @Test
    fun arabicTextIsNotEnglish() {
        val ar = listOf(
            "هذا النطاق مُخصص للاستخدام في أمثلة التوثيق دون الحاجة إلى إذن",
            "هذه ليست خدمة، يُرجى تجنب الاعتماد عليها لأغراض الاختبار والمراقبة",
        )
        assertFalse(ArticleTranslator.isEnglish(ar))
    }

    @Test
    fun cardTranslationFallsBackToOriginalWithExplicitNote() {
        val card = ResourceCard(
            id = "r_en", title = "A new study of large language models",
            summary = "The paper describes a faster memory management approach",
            url = "https://example.com/paper", domain = "example.com",
            kind = "article", tags = emptyList(), score = 0.5, why = "", at = "",
            liked = false, faved = false, comments = 0,
        )
        val plan = ArticleTranslator.cardPlan(listOf(card))
        assertEquals(mapOf("r_en" to listOf(card.title, card.summary)), plan)
        val degraded = ArticleTranslator.mergeCardTranslations(
            listOf(card), plan,
            mapOf("r_en" to Result.failure(IllegalStateException("翻译服务不可达"))),
        )
        assertEquals(card.title, degraded[0].title)
        assertEquals(card.summary, degraded[0].summary)
        assertEquals("原文 · 翻译暂不可达", degraded[0].trNote)
        assertTrue(degraded[0].titleZh.isEmpty())

        val ok = ArticleTranslator.mergeCardTranslations(
            listOf(card), plan,
            mapOf("r_en" to Result.success(mapOf(0 to "大语言模型新研究", 1 to "论文提出更快的内存管理方法"))),
        )
        assertEquals("大语言模型新研究", ok[0].displayTitle)
        assertEquals("论文提出更快的内存管理方法", ok[0].displaySummary)
        assertEquals("已译成中文", ok[0].trNote)
        // 已处理的卡片不再重复进入翻译计划
        assertTrue(ArticleTranslator.cardPlan(ok).isEmpty())
    }

    @Test
    fun previewTranslationDegradesExplicitly() {
        val p = LinkPreview(
            url = "https://example.com/a",
            title = "Release notes for the latest hardware platform",
            description = "Improved power efficiency and faster local inference",
        )
        val plan = ArticleTranslator.previewPlan(mapOf(p.url to p))
        assertEquals(mapOf(p.url to listOf(p.title, p.description)), plan)
        val degraded = ArticleTranslator.mergePreviewTranslations(
            mapOf(p.url to p), plan,
            mapOf(p.url to Result.failure(IllegalStateException("offline"))),
        )
        assertEquals(p.title, degraded[p.url]?.displayTitle)
        assertEquals("原文 · 翻译暂不可达", degraded[p.url]?.trNote)
        val ok = ArticleTranslator.mergePreviewTranslations(
            mapOf(p.url to p), plan,
            mapOf(p.url to Result.success(mapOf(0 to "最新版本说明", 1 to "能效与本地推理提升"))),
        )
        assertEquals("最新版本说明", ok[p.url]?.displayTitle)
        assertEquals("能效与本地推理提升", ok[p.url]?.displayDescription)
        assertEquals("已译成中文", ok[p.url]?.trNote)
    }
}
