package app.skynet.tianwang.next

import org.json.JSONArray
import org.junit.Assert.assertEquals
import org.junit.Test

/**
 * 云侧 JSON → 界面模型的解析。
 *
 * 原来这段全靠「界面上显示得对不对」来验，字段名写错一个字母就是一片空白，
 * 而空白和「服务端没数据」在界面上长得一模一样。这里把形状钉住。
 */
class JsonParseTest {

    @Test
    fun `网关快照 —— 活死与完整协议头`() {
        val arr = JSONArray(
            """
            [
              {"id":"freellmapi","alive":true,"base":"http://127.0.0.1:3001/v1",
               "latency_ms":12,"models":["a","b"]},
              {"id":"ovh","alive":false,"base":"https://oai.example.com"}
            ]
            """.trimIndent()
        )
        val gs = arr.toGateways()

        assertEquals(2, gs.size)
        assertEquals("freellmapi", gs[0].id)
        assertEquals("活", gs[0].status)
        // 保留原协议头，否则 https 网关会被 ModelCatalog.cloud 强拼成 http
        assertEquals("http://127.0.0.1:3001/v1", gs[0].endpoint)
        assertEquals(12, gs[0].latencyMs)
        assertEquals(2, gs[0].modelCount)

        assertEquals("死", gs[1].status)
        assertEquals("https://oai.example.com", gs[1].endpoint)
        // 没有 models 字段时不能当 1 个，必须是 0
        assertEquals(0, gs[1].modelCount)
    }

    @Test
    fun `空数组与数组里的非对象元素`() {
        assertEquals(0, JSONArray("[]").toGateways().size)
        // 服务端理论上不会给 null，但半截 JSON 会，这时该跳过而不是抛
        assertEquals(1, JSONArray("""[null,{"id":"only"}]""").toGateways().size)
    }
}
