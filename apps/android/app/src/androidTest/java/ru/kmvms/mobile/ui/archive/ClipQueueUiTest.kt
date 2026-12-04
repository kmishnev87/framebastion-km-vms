package ru.kmvms.mobile.ui.archive

import androidx.compose.runtime.CompositionLocalProvider
import androidx.compose.foundation.layout.Box
import androidx.compose.foundation.layout.size
import androidx.compose.foundation.layout.fillMaxWidth
import androidx.compose.ui.Modifier
import androidx.compose.ui.platform.testTag
import androidx.compose.ui.unit.dp
import androidx.compose.ui.test.*
import androidx.compose.ui.test.junit4.createComposeRule
import androidx.test.ext.junit.runners.AndroidJUnit4
import androidx.test.platform.app.InstrumentationRegistry
import kotlinx.coroutines.flow.first
import kotlinx.coroutines.launch
import kotlinx.coroutines.runBlocking
import kotlinx.coroutines.withTimeout
import okhttp3.mockwebserver.Dispatcher
import okhttp3.mockwebserver.MockResponse
import okhttp3.mockwebserver.MockWebServer
import okhttp3.mockwebserver.RecordedRequest
import org.json.JSONObject
import org.junit.Assert.*
import org.junit.Rule
import org.junit.Test
import org.junit.runner.RunWith
import ru.kmvms.mobile.R
import ru.kmvms.mobile.archive.ArchiveApi
import ru.kmvms.mobile.archive.ArchiveCamera
import ru.kmvms.mobile.archive.ClipLimits
import ru.kmvms.mobile.archive.ClipNotices
import ru.kmvms.mobile.chronology.ChronologyState
import ru.kmvms.mobile.ui.chronology.ClipRulerPreview
import ru.kmvms.mobile.ui.chronology.ChronologyPanels
import ru.kmvms.mobile.ui.chronology.TimelineRuler
import ru.kmvms.mobile.ui.chronology.clipRulerViewport
import ru.kmvms.mobile.core.ServerAddress
import ru.kmvms.mobile.data.NasApi
import ru.kmvms.mobile.ui.KMVMSTheme
import java.time.LocalDateTime
import java.time.LocalDate
import java.time.OffsetDateTime
import java.time.ZoneId
import java.time.ZoneOffset
import java.io.File
import java.util.UUID
import java.util.concurrent.atomic.AtomicBoolean
import java.util.concurrent.atomic.AtomicReference

@RunWith(AndroidJUnit4::class)
class ClipQueueUiTest {
    @get:Rule val compose = createComposeRule()
    private val camera = ArchiveCamera(7, "Fixture camera", false)
    private val from = OffsetDateTime.parse("2026-01-01T01:00:00Z")
    private val until = from.plusMinutes(10)

    @Test fun changingStartClearsIncompatibleEndAndLimitsUsePhysicalTime() {
        val zone = ZoneId.of("America/New_York")
        assertNull(clipInstant(LocalDateTime.parse("2026-03-08T02:30"), zone))
        val spring = clipInstant(LocalDateTime.parse("2026-03-07T18:00"), zone)!!
        assertEquals("2026-03-08T19:00", spring.plusHours(24).atZoneSameInstant(zone).toLocalDateTime().toString())
        val submitted = AtomicBoolean(false)
        compose.setContent { KMVMSTheme {
            ClipForm(listOf(camera), ZoneOffset.UTC, ClipLimits(86400, false), false,
                ClipDraft(camera.id, "Fixture", from, until)) { _, _, _, _ -> submitted.set(true) }
        } }
        compose.onNodeWithTag("create-clip").assertIsEnabled()
        compose.onNodeWithTag("clip-start-time").performClick()
        compose.onNodeWithTag("clip-start-hour").performTextReplacement("02")
        compose.onNodeWithTag("clip-start-time-confirm").performClick()
        compose.onNodeWithTag("clip-range-error").assertIsDisplayed()
        compose.onNodeWithTag("create-clip").assertIsNotEnabled()
        assertFalse(submitted.get())
    }

    @Test fun typedEndAfterTwentyFourHoursUsesTheExactLimit() {
        val result = AtomicReference<OffsetDateTime>()
        compose.setContent { KMVMSTheme {
            ClipForm(listOf(camera), ZoneOffset.UTC, ClipLimits(86400, false), false,
                ClipDraft(camera.id, "", from, from.plusHours(23))) { _, _, _, end -> result.set(end) }
        } }
        compose.onNodeWithTag("clip-end-time").performClick()
        compose.onNodeWithTag("clip-end-hour").performTextReplacement("03")
        compose.onNodeWithTag("clip-end-time-confirm").assertIsEnabled().performClick()
        compose.onNodeWithTag("clip-end-time").assertTextContains("02.01.2026 01:00:00")
        compose.onNodeWithTag("create-clip").assertIsEnabled().performClick()
        compose.runOnIdle { assertEquals(from.plusHours(24), result.get()) }
    }

    @Test fun rulerPreviewsFiveLanesWithoutSeekingOrChangingTheStoredViewport() {
        val start = from.toInstant().toEpochMilli()
        val selection = ClipSelection(3L,start,until.toInstant().toEpochMilli())
        val viewport = clipRulerViewport(selection, ZoneOffset.UTC)
        assertEquals(15*60_000L, viewport.span)
        assertTrue(viewport.start < selection.start && viewport.end > selection.end)
        val state = ChronologyState(start-600_000, listOf(1,2,3,4,5), day=LocalDate.of(2026,1,1))
        val clip = androidx.compose.runtime.mutableStateOf<ClipRulerPreview?>(null)
        val sought = AtomicBoolean(false)
        val observed = AtomicReference<Pair<Long,Long>>()
        compose.setContent { KMVMSTheme {
            TimelineRuler(state, emptyList(), { sought.set(true) }, { a,b -> observed.set(a to b) },
                clipPreview=clip.value,readOnly=clip.value!=null)
        } }
        val original=observed.get()
        compose.runOnIdle { clip.value=ClipRulerPreview(selection,viewport,state.selected,emptyMap()) }
        compose.onNodeWithTag("clip-timeline-ranges").assertIsDisplayed().performTouchInput { click(center) }
        assertFalse(sought.get())
        assertEquals(original,observed.get())
        compose.runOnIdle { clip.value=null }
        compose.onNodeWithTag("timeline-ranges").assertIsDisplayed()
        assertEquals(original,observed.get())
    }

    @Test fun packagePickerPreviewsAndSubmitsWorkspaceOrderWithoutLegacyCalls() = verifyPackagePicker(false)

    @Test fun timelineZipUsesTheSamePackageQueueWithoutAnExtraChoice() = verifyPackagePicker(true)

    private fun verifyPackagePicker(portable: Boolean): Unit = MockWebServer().use { server ->
        val ordered = listOf(7L, 3L, 14L, 2L)
        val cameras = ordered.map { ArchiveCamera(it, "Angle $it", false) }
        val preview = AtomicReference<List<Long>>()
        val submitted = AtomicReference<List<Long>>()
        val mode = AtomicReference<String>()
        val wrongPath = AtomicBoolean(false)
        val packageId = UUID.randomUUID().toString()
        val rows = ordered.joinToString(",") { id ->
            """{"camera_id":$id,"label":"Angle $id","status":"${if (id == 2L) "no_recordings" else "queued"}","recorded_seconds":${if (id == 2L) 0 else 20},"estimated_bytes":50}"""
        }
        server.dispatcher = object : Dispatcher() {
            override fun dispatch(request: RecordedRequest): MockResponse {
                val path = request.requestUrl!!.encodedPath
                return MockResponse().setHeader("Content-Type", "application/json").apply {
                    when (path) {
                        "/api/archive/exports/limits" -> setBody("""{"max_duration_seconds":86400,"background_queue":true,"package_exports":true,"portable_timeline_exports":$portable}""")
                        "/api/archive/exports" -> if (request.method == "POST") { wrongPath.set(true); setResponseCode(409) }
                            else setBody("""{"items":[],"has_more":false}""")
                        "/api/archive/exports/package/preview", "/api/archive/exports/package" -> {
                            val value = JSONObject(request.body.readUtf8())
                            val ids = value.getJSONArray("camera_ids").let { array -> (0 until array.length()).map(array::getLong) }
                            if(path.endsWith("preview")) {
                                if (value.has("mode")) wrongPath.set(true)
                                preview.set(ids)
                                setBody("""{"items":[$rows],"exportable_count":3,"estimated_bytes":150,"can_start":true}""")
                            } else {
                                mode.set(value.optString("mode"))
                                submitted.set(ids)
                                assertNotNull(value.getString("request_id"))
                                setBody("""{"id":"$packageId","title":"Fixture package","status":"queued","package":{"mode":"${mode.get()}","selected_count":4,"ready_count":0,"items":[$rows]}}""")
                            }
                        }
                        else -> setResponseCode(404)
                    }
                }
            }
        }
        val nas = NasApi(ServerAddress.parse(server.url("/").toString())).apply { useSession("fixture-access") }
        val archive = ArchiveApi(nas)
        compose.setContent { KMVMSTheme {
            ClipsScreen(archive, cameras, ZoneOffset.UTC, {}, {}, ClipDraft(0,"",from,until), multiCamera = true)
        } }
        compose.waitUntil(10_000) { server.requestCount >= 2 }
        compose.onNodeWithTag("clip-camera").performClick()
        compose.onNodeWithTag("clip-camera-all").assertIsDisplayed().performClick()
        compose.onNodeWithTag("clip-camera-2").performClick()
        compose.onNodeWithTag("clip-camera-2").performClick()
        captureFixture("android-package-picker.png")
        compose.onNodeWithTag("clip-camera-done").assertIsDisplayed().performClick()
        compose.waitUntil(10_000) { preview.get()==ordered && compose.onAllNodes(hasTestTag("create-clip") and isEnabled()).fetchSemanticsNodes().isNotEmpty() }
        captureFixture("android-package-preview.png")
        compose.onNodeWithTag("clip-portable-format").assertDoesNotExist()
        if (portable) {
            val hint = InstrumentationRegistry.getInstrumentation().targetContext.getString(R.string.clip_portable_gaps)
            compose.onNodeWithText(hint).assertExists()
            captureFixture("android-portable-export.png")
        }
        compose.onNodeWithTag("create-clip").performClick()
        compose.waitUntil(10_000) { submitted.get()!=null }
        assertEquals(ordered,submitted.get())
        assertEquals(if (portable) "chronology" else "", mode.get())
        assertFalse(wrongPath.get())
        compose.onNodeWithTag("clip-saved-tab").assertIsSelected()
        compose.onNodeWithTag("clip-row-$packageId").assertIsDisplayed()
    }

    @Test fun packageSelectionDoesNotSilentlyDropASeventeenthCamera() {
        val cameras = (1L..17L).map { ArchiveCamera(it, "Angle $it", false) }
        compose.setContent { KMVMSTheme {
            ClipForm(cameras, ZoneOffset.UTC, ClipLimits(86400, false, packages = true), false,
                ClipDraft(0, "", from, until), allowMultiple = true) { _, _, _, _ -> }
        } }
        compose.onNodeWithTag("clip-camera").performClick()
        compose.onNodeWithTag("clip-camera-all").assertIsDisplayed().assertIsNotEnabled()
        compose.onNodeWithTag("clip-camera-limit").assertIsDisplayed()
        (1L..16L).forEach { id ->
            compose.onNodeWithTag("clip-camera-$id").performScrollTo().assertIsDisplayed().performClick()
        }
        compose.onNodeWithTag("clip-camera-17").performScrollTo().assertIsDisplayed().assertIsNotEnabled()
        compose.onNodeWithTag("clip-camera-16").performClick()
        compose.onNodeWithTag("clip-camera-17").assertIsEnabled().performClick()
        compose.onNodeWithTag("clip-camera-all").assertIsDisplayed()
        compose.onNodeWithTag("clip-camera-done").assertIsDisplayed().performClick()
        compose.onNodeWithTag("create-clip").assertIsEnabled()
    }

    @Test fun shortViewportPlacesExportBesideTheTimelineWithoutSqueezingItsControls() {
        val start = from.toInstant().toEpochMilli()
        val state = ChronologyState(start,listOf(camera.id),day=from.toLocalDate())
        compose.setContent { KMVMSTheme {
            Box(Modifier.size(350.dp, 238.dp)) {
                ChronologyPanels(sideBySide=true, ruler = {
                    Box(Modifier.fillMaxWidth().testTag("fixture-ruler")) {
                        TimelineRuler(state, emptyList(), {}, { _, _ -> }, readOnly=true)
                    }
                }, workspace = {
                    ClipForm(listOf(camera), ZoneOffset.UTC, ClipLimits(86400, false), false,
                        ClipDraft(camera.id, "", from, until)) { _, _, _, _ -> }
                })
            }
        } }
        val ruler = compose.onNodeWithTag("fixture-ruler").assertIsDisplayed().getUnclippedBoundsInRoot()
        val picker = compose.onNodeWithTag("clip-camera").assertIsDisplayed().getUnclippedBoundsInRoot()
        val create = compose.onNodeWithTag("create-clip").assertIsDisplayed().getUnclippedBoundsInRoot()
        assertTrue(picker.left > ruler.right)
        assertTrue(create.top > picker.bottom)
        assertTrue(create.bottom - create.top >= 47.dp)
    }

    private fun captureFixture(name: String) {
        if (InstrumentationRegistry.getArguments().getString("captureClipFixture") != "true") return
        val instrumentation = InstrumentationRegistry.getInstrumentation()
        compose.waitForIdle()
        val bitmap = checkNotNull(instrumentation.uiAutomation.takeScreenshot())
        val directory = instrumentation.targetContext.filesDir
        File(directory, name).outputStream().use { bitmap.compress(android.graphics.Bitmap.CompressFormat.PNG, 100, it) }
        bitmap.recycle()
    }

    @Test fun submitEnqueuesAndSecondTabReopensExactClipFromPersistentReceipt() = MockWebServer().use { server ->
        val requestId = AtomicReference<String>()
        val legacyCall = AtomicBoolean(false)
        val done = AtomicBoolean(false)
        val chosen = UUID.randomUUID().toString()
        fun row(id: String) = """{"id":"$id","title":"Queued fixture","camera":{"id":7,"label":"Fixture camera"},"status":"${if (done.get()) "done" else "queued"}","can_cancel":${!done.get()},"download_ready":${done.get()},"output_duration_seconds":300}"""
        server.dispatcher = object : Dispatcher() {
            override fun dispatch(request: RecordedRequest): MockResponse {
                val path = request.requestUrl!!.encodedPath
                return MockResponse().setHeader("Content-Type", "application/json").apply {
                    when {
                        path.endsWith("/limits") -> setBody("""{"max_duration_seconds":86400,"background_queue":true}""")
                        path.endsWith("/preview") -> setBody("""{"recorded_seconds":300,"gap_seconds":300,"estimated_bytes":2000,"can_start":true}""")
                        path.endsWith("/generate") -> { legacyCall.set(true); setResponseCode(409) }
                        path.endsWith("/activity") -> setBody("""{"items":[${row(requestId.get() ?: chosen)}]}""")
                        path == "/api/archive/exports" && request.method == "POST" -> {
                            val values = JSONObject(request.body.readUtf8())
                            if (!values.optBoolean("background")) legacyCall.set(true)
                            val id = values.getString("request_id")
                            requestId.set(id)
                            setBody(row(id))
                        }
                        path == "/api/archive/exports" -> setBody("""{"items":[],"has_more":false}""")
                        path.startsWith("/api/archive/exports/") -> setBody(row(path.substringAfterLast('/')))
                        else -> setResponseCode(404)
                    }
                }
            }
        }
        val nas = NasApi(ServerAddress.parse(server.url("/").toString())).apply { useSession("fixture-access") }
        val api = ArchiveApi(nas)
        val profile = "clip-test-${UUID.randomUUID()}"
        val context = InstrumentationRegistry.getInstrumentation().targetContext
        val notices = ClipNotices(context, profile, 1)
        val focus = androidx.compose.runtime.mutableStateOf<String?>(null)
        compose.setContent { KMVMSTheme { CompositionLocalProvider(LocalClipNotices provides notices) {
            ClipsScreen(api, listOf(camera), ZoneOffset.UTC, {}, {}, ClipDraft(camera.id,"",from,until), focusId = focus.value)
        } } }
        compose.waitUntil(10_000) { compose.onAllNodes(hasTestTag("create-clip") and isEnabled()).fetchSemanticsNodes().isNotEmpty() }
        compose.onNodeWithTag("create-clip").performClick()
        compose.waitUntil(10_000) { requestId.get() != null }
        val id = requestId.get()
        assertFalse(legacyCall.get())
        done.set(true)
        val persisted = ClipNotices(context, profile, 1)
        runBlocking {
            val watcher = kotlinx.coroutines.CoroutineScope(kotlinx.coroutines.Dispatchers.IO)
            val task = watcher.launch { persisted.watch(api) }
            try { assertEquals(id, withTimeout(8_000) { persisted.activity.first { it.any { row -> row.ready } }.first().id }) }
            finally { task.cancel() }
        }
        compose.runOnIdle { focus.value = id }
        compose.waitUntil(10_000) { compose.onAllNodes(hasTestTag("download-clip-$id") and isEnabled()).fetchSemanticsNodes().isNotEmpty() }
        compose.onNodeWithTag("clip-saved-tab").assertIsSelected()
        compose.onNodeWithTag("clip-row-$id").assertIsDisplayed()
        persisted.dismiss(id)
    }
}
