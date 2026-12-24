package app.skynet.tianwang.next

import org.json.JSONArray
import org.junit.Assert.assertEquals
import org.junit.Assert.assertTrue
import org.junit.Test

/**
 * /api/agent SSE 事件分派与网关状态卡。
 *
 * agent_server.py 实发 meta / error 两类事件；漏掉 error 会让对话页永久卡「生成中」。
 */
class NetDispatchTest {

    private fun dispatch(event: String, data: String,
                         onStep: (ToolCall) -> Unit = {},
                         onAnswer: (String, List<ToolCall>) -> Unit = { _, _ -> },
                         onError: (String) -> Unit = {}): Boolean =
        Net.dispatch(event, data, mutableListOf(), onStep, onAnswer, onError)

    @Test
    fun `error 事件触发 onError 并终止流`() {
        var err = ""
        var answered = false
        val stop = dispatch(
            "error", """{"err":"RuntimeError: boom"}""",
            onAnswer = { _, _ -> answered = true },
            onError = { err = it },
        )
        assertTrue(stop)
        assertEquals("RuntimeError: boom", err)
        assertEquals(false, answered)
    }

    @Test
    fun `error 事件缺 err 时退回 error 字段或兜底文案`() {
        var err = ""
        dispatch("error", """{"error":"兜底错误"}""", onError = { err = it })
        assertEquals("兜底错误", err)
        dispatch("error", """{}""", onError = { err = it })
        assertEquals("云端报错（服务端未给原因）", err)
    }

    @Test
    fun `meta 事件不终止流也不触发回调`() {
        var called = false
        val stop = dispatch(
            "meta", """{"question":"你好"}""",
            onAnswer = { _, _ -> called = true },
            onError = { called = true },
        )
        assertEquals(false, stop)
        assertEquals(false, called)
    }

    @Test
    fun `answer 事件正常回调且不终止流`() {
        var answer = ""
        val stop = dispatch("answer", """{"answer":"好的","ok":true}""",
            onAnswer = { a, _ -> answer = a })
        assertEquals(false, stop)
        assertEquals("好的", answer)
    }

    @Test
    fun `网关状态卡保留 https 且不伪造直连模型名`() {
        val gws = JSONArray(
            """[{"id":"ovh","alive":true,"base":"https://oai.example.com/v1","models":["a","b"]}]"""
        ).toGateways()
        val profiles = ModelCatalog.cloud(gws, "unused-token")
        assertEquals(1, profiles.size)
        assertEquals("https://oai.example.com/v1", profiles[0].target)
        assertEquals("", profiles[0].model)
        assertTrue(profiles[0].label.contains("状态展示"))
    }
}
