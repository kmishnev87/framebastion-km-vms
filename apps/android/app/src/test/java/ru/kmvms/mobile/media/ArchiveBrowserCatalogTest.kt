package ru.kmvms.mobile.media

import kotlinx.coroutines.*
import kotlinx.coroutines.flow.first
import kotlinx.coroutines.test.UnconfinedTestDispatcher
import kotlinx.coroutines.test.setMain
import kotlinx.coroutines.test.resetMain
import okhttp3.mockwebserver.MockResponse
import okhttp3.mockwebserver.MockWebServer
import org.junit.Assert.*
import org.junit.Test
import ru.kmvms.mobile.archive.*
import ru.kmvms.mobile.core.ServerAddress
import ru.kmvms.mobile.data.NasApi
import java.time.LocalDate
import java.util.concurrent.TimeUnit

@OptIn(ExperimentalCoroutinesApi::class)
class ArchiveBrowserCatalogTest {
    private val catalog = """{"items":["Yard"],"export_items":[],"camera_items":[{"id":"9","name":"Yard","deleted":true,"value":"camera:9"}]}"""
    private val page = """{"items":[],"total":1,"pagination":{"has_more":false},"timezone":{"id":"UTC"}}"""
    private fun browser(server: MockWebServer) = ArchiveBrowser(ArchiveApi(NasApi(ServerAddress.parse(server.url("/").toString())).apply { useSession("fixture") }))

    @Test fun restoredCameraWaitsForDelayedCatalogInsteadOfSearchingItsTokenAsAName() = runBlocking {
        Dispatchers.setMain(UnconfinedTestDispatcher())
        try { MockWebServer().use { server ->
            server.enqueue(MockResponse().setBody(catalog).setBodyDelay(400, TimeUnit.MILLISECONDS))
            server.enqueue(MockResponse().setBody(page))
            val browser = browser(server)
            try {
                browser.search("camera:9", null)
                assertEquals("/api/recordings/cameras", server.takeRequest(2, TimeUnit.SECONDS)!!.path)
                assertNull("No file query until catalog identity is known", server.takeRequest(100, TimeUnit.MILLISECONDS))
                withTimeout(5000) { browser.state.first { !it.loading && it.total == 1 } }
                val request = server.takeRequest(2, TimeUnit.SECONDS)!!.requestUrl!!
                assertEquals("9", request.queryParameter("camera_id"))
                assertNull(request.queryParameter("camera"))
                assertTrue(browser.state.value.cameras.single().deleted)
            } finally { browser.close(); withTimeout(5_000) { browser.awaitClosed() } }
        } } finally { Dispatchers.resetMain() }
    }

    @Test fun refreshRetriesAFailedCatalogAndKeepsTheSavedCameraIdentity() = runBlocking {
        Dispatchers.setMain(UnconfinedTestDispatcher())
        try { MockWebServer().use { server ->
            server.enqueue(MockResponse().setResponseCode(503).setBody("{}"))
            val browser = browser(server)
            try {
                withTimeout(5000) { browser.state.first { it.failed } }
                assertEquals("/api/recordings/cameras", server.takeRequest(2, TimeUnit.SECONDS)!!.path)
                server.enqueue(MockResponse().setBody(catalog)); server.enqueue(MockResponse().setBody(page))
                browser.search("camera:9", null)
                withTimeout(5000) { browser.state.first { !it.loading && !it.failed && it.total == 1 } }
                assertEquals("/api/recordings/cameras", server.takeRequest(2, TimeUnit.SECONDS)!!.path)
                assertEquals("9", server.takeRequest(2, TimeUnit.SECONDS)!!.requestUrl!!.queryParameter("camera_id"))
            } finally { browser.close(); withTimeout(5_000) { browser.awaitClosed() } }
        } } finally { Dispatchers.resetMain() }
    }

    @Test fun moreReusesOnlyMatchingSummaryRevisionsAndKeepsPaginationCursor() = runBlocking {
        Dispatchers.setMain(UnconfinedTestDispatcher())
        try { MockWebServer().use { server ->
            fun rows(id: Int, total: String, revision: String?, more: Boolean) =
                """{"items":[{"segment_id":$id,"camera_id":9,"camera":"Yard","filename":"fixture.mkv"}],
                  "total":$total,"pagination":{"has_more":$more},"timezone":{"id":"UTC"}${revision?.let { ",\"summary_revision\":\"$it\"" }.orEmpty()}}"""
            fun respond(body: String) { server.enqueue(MockResponse().setBody(body)) }
            fun request() = server.takeRequest(2, TimeUnit.SECONDS)!!.requestUrl!!
            respond(catalog)
            respond(rows(1, "90", "a", true))
            val browser = browser(server)
            try {
                browser.search("camera:9", null)
                withTimeout(5000) { browser.state.first { !it.loading && it.total == 90 } }
                assertEquals("/api/recordings/cameras", request().encodedPath)
                assertNull(request().queryParameter("summary_revision"))

                respond(rows(1, "null", "a", true))
                browser.more()
                withTimeout(5000) { browser.state.first { !it.loading && !it.failed } }
                val same = request()
                assertEquals("1", same.queryParameter("offset"))
                assertEquals("false", same.queryParameter("include_summary"))
                assertEquals("a", same.queryParameter("summary_revision"))
                assertEquals(90, browser.state.value.total)
                assertEquals(1, browser.state.value.items.size)

                respond(rows(2, "99", "b", true))
                browser.more()
                withTimeout(5000) { browser.state.first { !it.loading && it.total == 99 } }
                assertEquals("2", request().queryParameter("offset"))
                assertEquals(2, browser.state.value.items.size)

                respond(rows(3, "null", null, true))
                respond(rows(3, "100", null, false))
                browser.more()
                withTimeout(5000) { browser.state.first { !it.loading && it.total == 100 } }
                assertEquals("b", request().queryParameter("summary_revision"))
                assertNull(request().queryParameter("summary_revision"))

                respond(rows(4, "1", null, false))
                browser.search("camera:9", LocalDate.of(2026, 11, 21))
                withTimeout(5000) { browser.state.first { !it.loading && it.total == 1 } }
                assertEquals("2026-11-21", request().queryParameter("date"))
                assertEquals(4L, browser.state.value.items.single().id)
            } finally { browser.close(); withTimeout(5000) { browser.awaitClosed() } }
        } } finally { Dispatchers.resetMain() }
    }
}
