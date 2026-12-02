package ru.kmvms.mobile.ui

import android.graphics.Bitmap
import android.util.Base64
import androidx.compose.ui.graphics.asAndroidBitmap
import androidx.compose.ui.test.*
import androidx.compose.ui.test.junit4.createComposeRule
import androidx.test.ext.junit.runners.AndroidJUnit4
import androidx.test.platform.app.InstrumentationRegistry
import okhttp3.mockwebserver.Dispatcher
import okhttp3.mockwebserver.MockResponse
import okhttp3.mockwebserver.MockWebServer
import okhttp3.mockwebserver.RecordedRequest
import org.json.JSONArray
import org.json.JSONObject
import org.junit.Assert.*
import org.junit.Rule
import org.junit.Test
import org.junit.runner.RunWith
import ru.kmvms.mobile.R
import ru.kmvms.mobile.core.ServerAddress
import ru.kmvms.mobile.data.NasApi
import ru.kmvms.mobile.ui.recording.RecordingCenterScreen
import java.io.ByteArrayOutputStream
import java.io.File
import java.util.concurrent.atomic.AtomicInteger
import java.util.concurrent.atomic.AtomicReference

@RunWith(AndroidJUnit4::class)
class RecordingCenterUiTest {
    @get:Rule val compose = createComposeRule()

    private fun str(id: Int) = InstrumentationRegistry.getInstrumentation().targetContext.getString(id)

    private class Fixture(private val supportsAI: Boolean = false, private val supportsFrames: Boolean = false,
                          private val supportsSchedule: Boolean = false) : Dispatcher() {
        val emergency = AtomicReference(false)
        val toggle = AtomicReference<JSONObject>()
        val policy = AtomicReference<JSONObject>()
        val retry = AtomicReference<String>()
        val groupWrites = AtomicReference<List<JSONObject>>(emptyList())
        val groupState = AtomicReference(JSONObject("""{"enabled":false,"prebuffer_seconds":30,"postrecord_minutes":2,"revision":4}"""))
        val savedFrameReads = AtomicInteger()
        val frameCaptures = AtomicInteger()

        private fun frame(reference: String, match: Boolean): JSONObject {
            val bmp = Bitmap.createBitmap(16, 9, Bitmap.Config.ARGB_8888)
            bmp.eraseColor(if (reference == "new.frame") 0xff008866.toInt() else 0xff334477.toInt())
            val image = ByteArrayOutputStream().use {
                bmp.compress(Bitmap.CompressFormat.PNG, 100, it)
                Base64.encodeToString(it.toByteArray(), Base64.NO_WRAP)
            }
            bmp.recycle()
            return JSONObject().put("width", 16).put("height", 9).put("image", image)
                .put("reference", reference).put("matching_saved", match)
        }

        private fun row(id: Int, name: String, state: String): JSONObject {
            val saved = policy.get()?.optJSONObject("policy").takeIf { id == 1 }
            return JSONObject().put("camera_id", id).put("name", name)
                .put("protocol", "onvif").put("events_enabled", true).put("recording_enabled", state != "paused")
                .put("schedule_supported", supportsSchedule)
                .put("editor_frames_writable", supportsFrames)
                .put("policy", saved?.let { JSONObject(it.toString()).put("revision", 5) } ?: JSONObject()
                    .put("revision", 4).put("mode", if (state == "linked_source_fault") "linked" else "continuous")
                    .put("source", if (supportsFrames && id == 1) "ai" else "none")
                    .put("profile", if (state == "linked_source_fault") "economical" else "none")
                    .put("linked_camera_id", if (id == 2) 1 else JSONObject.NULL))
                .put("runtime", JSONObject().put("actual_status", state).put("legacy_recording_mode", "always").put("ai_available", supportsAI).apply {
                    if (state == "linked_source_fault") {
                        put("retry_camera_id", 1); put("emergency_requested", true)
                        put("incident", JSONObject().put("reason", "timeout").put("failed_attempts", 5))
                    }
                })
        }

        override fun dispatch(request: RecordedRequest): MockResponse {
            val path = request.path.orEmpty()
            val response = when {
                path == "/api/ai-recording/cameras" -> JSONObject().put("cameras", JSONArray()
                    .put(row(1, "Garden", "paused")).put(row(2, "Gate", "linked_source_fault")))
                path == "/api/ai-recording/cameras/1" && request.method == "PUT" -> {
                    policy.set(JSONObject(request.body.readUtf8())); row(1, "Garden", "paused")
                }
                supportsFrames && path == "/api/ai-recording/cameras/1/rule-frame/saved" -> {
                    savedFrameReads.incrementAndGet()
                    frame(policy.get()?.optString("editor_frame_reference") ?: "old.frame", true)
                }
                supportsFrames && path.startsWith("/api/ai-recording/cameras/1/rule-frame?") && request.method == "POST" -> {
                    frameCaptures.incrementAndGet()
                    frame("new.frame", false)
                }
                path == "/api/ai-recording/emergency" -> {
                    if (request.method == "PUT") {
                        val body = JSONObject(request.body.readUtf8())
                        toggle.set(body); emergency.set(body.getBoolean("enabled"))
                    }
                    JSONObject().put("enabled", emergency.get())
                }
                path == "/api/ai-recording/group" -> {
                    if (request.method == "PUT") {
                        val body = JSONObject(request.body.readUtf8())
                        val previous = groupState.get()
                        if (body.getInt("expected_revision") != previous.getInt("revision"))
                            return MockResponse().setResponseCode(409)
                        groupWrites.updateAndGet { it + body }
                        groupState.set(JSONObject(body.toString()).apply {
                            remove("expected_revision")
                            put("revision",previous.getInt("revision")+1)
                        })
                    }
                    groupState.get()
                }
                path == "/api/ai-recording/cameras/1/retry" && request.method == "POST" -> {
                    retry.set(path); JSONObject().put("status", "queued")
                }
                else -> return MockResponse().setResponseCode(404)
            }
            return MockResponse().setHeader("Content-Type", "application/json").setBody(response.toString())
        }
    }

    private fun screen(server: MockWebServer, canSettings: Boolean, messages: (String) -> Unit = {}) {
        val api = NasApi(ServerAddress.parse(server.url("/").toString())).apply { useSession("local-fixture") }
        compose.setContent { KMVMSTheme { RecordingCenterScreen(api, canSettings, messages) } }
        compose.waitUntil(10_000) { compose.onAllNodesWithTag("recording-edit-1").fetchSemanticsNodes().isNotEmpty() }
    }

    @Test fun recordingHoursAndAlertChoiceAreSavedTogetherOnlyOnConfirm() = MockWebServer().use { server ->
        val fixture = Fixture(supportsSchedule = true)
        server.dispatcher = fixture
        screen(server, true)
        compose.onNodeWithTag("recording-edit-1").performClick()
        compose.onNodeWithTag("recording-mode").performClick()
        compose.onNodeWithText(str(R.string.rec_m_scheduled)).performClick()
        compose.onNodeWithTag("recording-schedule-week").assertExists()
        compose.onNodeWithText(str(R.string.rec_schedule_alerts), useUnmergedTree = true).assertDoesNotExist()
        compose.onNodeWithTag("recording-save").assertIsNotEnabled()
        compose.onNodeWithTag("recording-add-window").performScrollTo().performClick()
        compose.onNodeWithTag("recording-analytics").performScrollTo().performClick()
        compose.onNodeWithText(str(R.string.rec_a_camera)).performClick()
        val follow = compose.onNodeWithText(str(R.string.rec_schedule_alerts_schedule))
        follow.performScrollTo().performClick()
        assertNull(fixture.policy.get())
        compose.onNodeWithTag("recording-save").assertIsEnabled().performClick()
        compose.waitUntil(8_000) { fixture.policy.get() != null }
        val request = fixture.policy.get()
        val policy = request.getJSONObject("policy")
        assertFalse(request.has("schedule_capable"))  // Only needed when discarding an existing schedule.
        assertEquals("scheduled", policy.getString("mode"))
        assertEquals("camera", policy.getString("source"))
        assertEquals("none", policy.getString("profile"))
        assertEquals("schedule", policy.getJSONObject("schedule").getString("alerts"))
        assertEquals(1, policy.getJSONObject("schedule").getJSONArray("windows").length())
        Unit
    }

    @Test fun groupSwitchAndTimingsRequireOneExplicitSaveAndNeverShowAToast() = MockWebServer().use { server ->
        val fixture = Fixture()
        val notices = AtomicReference<List<String>>(emptyList())
        server.dispatcher = fixture
        screen(server, true) { line -> notices.updateAndGet { it + line } }
        val switch = compose.onNodeWithTag("recording-group-toggle")
        val check = compose.onNodeWithTag("recording-group-save")
        val before = compose.onNodeWithTag("recording-group-before")
        val after = compose.onNodeWithTag("recording-group-after")
        compose.waitUntil(8_000) {
            compose.onAllNodes(hasTestTag("recording-group-toggle") and isEnabled()).fetchSemanticsNodes().isNotEmpty()
        }
        switch.assertIsOff()
        check.assertIsNotEnabled()
        val fields = listOf(before, after, check).map { it.getUnclippedBoundsInRoot() }
        fun center(box: androidx.compose.ui.unit.DpRect) = (box.top + (box.bottom - box.top) / 2).value
        if (InstrumentationRegistry.getArguments().getString("kmvmsCapture") == "true") {
            val image = compose.onNodeWithTag("recording-group-fields").captureToImage().asAndroidBitmap()
            val app = InstrumentationRegistry.getInstrumentation().targetContext
            File(app.cacheDir, "recording-group-compact.png").outputStream().use {
                image.compress(Bitmap.CompressFormat.PNG, 100, it)
            }
        }
        assertTrue("$fields", fields.take(2).all { (it.bottom - it.top).value <= 48.5f })
        fields.forEach { assertEquals("$fields", center(fields[0]), center(it), .75f) }
        switch.performClick().assertIsOn()
        check.assertIsEnabled()
        switch.performClick().assertIsOff()
        check.assertIsNotEnabled()
        switch.performClick()
        before.performTextReplacement("121")
        check.assertIsNotEnabled()
        before.performTextReplacement("0")
        after.performClick()
        compose.onNodeWithTag("recording-group-after-3").performClick()
        assertEquals(emptyList<JSONObject>(),fixture.groupWrites.get())
        check.performClick()
        compose.waitUntil(8_000) { fixture.groupWrites.get().size==1 }
        compose.waitUntil(8_000) {
            compose.onAllNodes(hasTestTag("recording-group-toggle") and isEnabled()).fetchSemanticsNodes().isNotEmpty()
        }
        val stored=fixture.groupWrites.get().single()
        assertTrue(stored.getBoolean("enabled"))
        assertEquals(0,stored.getInt("prebuffer_seconds"))
        assertEquals(3,stored.getInt("postrecord_minutes"))
        assertEquals(4,stored.getInt("expected_revision"))
        switch.assertIsOn()
        check.assertIsNotEnabled()
        switch.performClick().assertIsOff()
        assertEquals(1,fixture.groupWrites.get().size)
        check.performClick()
        compose.waitUntil(8_000) { fixture.groupWrites.get().size==2 }
        assertFalse(fixture.groupWrites.get().last().getBoolean("enabled"))
        assertEquals(5,fixture.groupWrites.get().last().getInt("expected_revision"))
        assertTrue(notices.get().isEmpty())
        Unit
    }

    @Test fun defaultDisabledAndEmergencyUpdateIsSharedAndRevisionGuarded() = MockWebServer().use { server ->
        val fixture = Fixture(); server.dispatcher = fixture
        screen(server, true)
        compose.waitUntil(10_000) { compose.onAllNodes(hasTestTag("recording-emergency") and isEnabled()).fetchSemanticsNodes().isNotEmpty() }
        compose.onNodeWithTag("recording-emergency").assertIsOff().performClick()
        compose.waitUntil(10_000) { fixture.toggle.get() != null }
        assertFalse(fixture.toggle.get().getBoolean("expected_enabled"))
        assertTrue(fixture.toggle.get().getBoolean("enabled"))
        compose.waitUntil(10_000) { compose.onAllNodes(hasTestTag("recording-emergency") and isOn()).fetchSemanticsNodes().isNotEmpty() }
        compose.onNodeWithTag("recording-status-1").assertTextEquals(str(R.string.rec_status_paused))
        compose.onNodeWithTag("recording-status-2").assertTextEquals(str(R.string.rec_status_linked_source_fault))
        Unit
    }

    @Test fun cameraEventsCanBeSavedWithoutUnpausingAndLinkToDependentsIsNotOffered() = MockWebServer().use { server ->
        val fixture = Fixture(); server.dispatcher = fixture
        screen(server, false)
        compose.onNodeWithTag("recording-emergency").assertDoesNotExist()
        compose.onNodeWithTag("recording-edit-1").performClick()
        compose.onNodeWithTag("recording-mode").performClick()
        compose.onNode(hasText(str(R.string.rec_m_linked)) and hasClickAction()).performClick()
        compose.onNodeWithTag("recording-source").assertIsNotEnabled()
        compose.onNodeWithTag("recording-save").assertIsNotEnabled()
        compose.onNodeWithTag("recording-mode").performClick()
        compose.onNode(hasText(str(R.string.rec_m_events)) and hasClickAction()).performClick()
        compose.onNodeWithTag("recording-profile").performClick()
        compose.onNode(hasText(str(R.string.rec_p_balanced)) and hasClickAction()).performClick()
        compose.onNodeWithTag("recording-save").performClick()
        compose.waitUntil(10_000) { fixture.policy.get() != null }
        val sent = fixture.policy.get()
        assertEquals(4, sent.getInt("expected_revision"))
        val policy = sent.getJSONObject("policy")
        assertEquals("events", policy.getString("mode"))
        assertEquals("camera", policy.getString("source"))
        assertEquals("balanced", policy.getString("profile"))
        assertEquals(30, policy.getInt("prebuffer_seconds"))
        assertFalse(policy.has("enabled"))
        compose.waitUntil(10_000) { compose.onAllNodesWithTag("recording-editor").fetchSemanticsNodes().isEmpty() }
        compose.onNodeWithTag("recording-status-1").assertTextEquals(str(R.string.rec_status_paused))
        Unit
    }

    @Test fun linkedFaultExplainsPendingProtectionAndRetriesTheActualSource() = MockWebServer().use { server ->
        val fixture = Fixture(); server.dispatcher = fixture
        val message = AtomicReference<String>()
        screen(server, true, message::set)
        compose.onNodeWithTag("recording-details-2").assertDoesNotExist()
        compose.onNodeWithTag("recording-edit-2").assertIsDisplayed()
        compose.onNodeWithTag("recording-status-2").performClick()
        compose.onNodeWithText(str(R.string.rec_reason_timeout)).assertIsDisplayed()
        compose.onNodeWithText(str(R.string.rec_emergency_pending)).assertIsDisplayed()
        compose.onNodeWithTag("recording-retry").performClick()
        compose.waitUntil(10_000) { message.get() != null }
        assertEquals("/api/ai-recording/cameras/1/retry", fixture.retry.get())
        assertEquals(str(R.string.rec_retry_queued), message.get())
    }

    @Test fun nasAiCanBeSelectedAndSavedWithoutTurningOnSceneChangeOrEconomy() = MockWebServer().use { server ->
        val fixture = Fixture(supportsAI = true); server.dispatcher = fixture
        screen(server, false)
        compose.onNodeWithTag("recording-edit-1").performClick()
        compose.onNodeWithTag("recording-mode").performClick()
        compose.onNode(hasText(str(R.string.rec_m_events_choose)) and hasClickAction()).performClick()
        compose.onNodeWithTag("recording-analytics").performClick()
        compose.onNode(hasText(str(R.string.rec_a_ai)) and hasClickAction()).performClick()
        compose.onNodeWithTag("recording-profile").performClick()
        compose.onNode(hasText(str(R.string.rec_p_economical)) and hasClickAction()).assertDoesNotExist()
        compose.onNode(hasText(str(R.string.rec_p_full_quality)) and hasClickAction()).performClick()
        compose.onNodeWithTag("recording-save").performClick()
        compose.waitUntil(10_000) { fixture.policy.get() != null }
        val policy = fixture.policy.get().getJSONObject("policy")
        assertEquals("ai", policy.getString("source"))
        assertEquals("full_quality", policy.getString("profile"))
        assertFalse(policy.getJSONArray("event_kinds").toString().contains("motion"))
    }

    @Test fun frameChangeOnlyIsSaveableAndReopensEvenWhenViewDiffers() = MockWebServer().use { server ->
        val fixture = Fixture(supportsAI = true, supportsFrames = true); server.dispatcher = fixture
        screen(server, false)
        fun editRules() {
            compose.onNodeWithTag("recording-edit-1").performClick()
            compose.onNodeWithTag("recording-open-ai-rules").performClick()
            compose.waitUntil(8_000) { compose.onAllNodesWithTag("ai-rule-frame").fetchSemanticsNodes().isNotEmpty() }
        }
        editRules()
        compose.onNodeWithTag("ai-rule-capture").performClick()
        compose.waitUntil(8_000) { compose.onAllNodesWithTag("ai-rule-frame-warning").fetchSemanticsNodes().isNotEmpty() }
        assertNull(fixture.policy.get())
        compose.onNodeWithTag("ai-rule-done").performClick()
        compose.onNodeWithTag("recording-save").assertIsEnabled().performClick()
        compose.waitUntil(8_000) { fixture.policy.get() != null }
        assertEquals("new.frame", fixture.policy.get().getString("editor_frame_reference"))
        assertFalse(fixture.policy.get().getJSONObject("policy").has("ai_rules"))
        compose.waitUntil(8_000) { compose.onAllNodesWithTag("recording-editor").fetchSemanticsNodes().isEmpty() }
        editRules()
        compose.onNodeWithTag("ai-rule-frame-warning").assertDoesNotExist()
        assertEquals(2, fixture.savedFrameReads.get())
        assertEquals(1, fixture.frameCaptures.get())
    }
}
