package ru.kmvms.mobile.chronology

import androidx.compose.runtime.*
import androidx.compose.ui.platform.LocalContext
import androidx.compose.ui.test.junit4.createComposeRule
import androidx.lifecycle.compose.collectAsStateWithLifecycle
import androidx.media3.common.util.UnstableApi
import androidx.test.ext.junit.runners.AndroidJUnit4
import androidx.test.platform.app.InstrumentationRegistry
import okhttp3.mockwebserver.Dispatcher
import okhttp3.mockwebserver.MockResponse
import okhttp3.mockwebserver.MockWebServer
import okhttp3.mockwebserver.RecordedRequest
import okio.Buffer
import org.junit.Assert.*
import org.junit.Rule
import org.junit.Test
import org.junit.runner.RunWith
import ru.kmvms.mobile.core.ServerAddress
import ru.kmvms.mobile.core.TimelinePhase
import ru.kmvms.mobile.data.NasApi
import ru.kmvms.mobile.ui.KMVMSTheme
import ru.kmvms.mobile.ui.chronology.TimelineFullscreen
import java.time.ZoneOffset
import java.time.Instant
import java.util.concurrent.CountDownLatch
import java.util.concurrent.TimeUnit

@UnstableApi
@RunWith(AndroidJUnit4::class)
class ChronologyLookupConcurrencyTest {
    @get:Rule val compose = createComposeRule()

    @Test fun eventStartsTheSelectedRecordingAtItsTargetAfterForegroundWithoutPressingPlay() {
        val instrumentation = InstrumentationRegistry.getInstrumentation()
        val media = instrumentation.context.assets.open("archive-indexed-fixture.mp4").use { it.readBytes() }
        val start = 1_700_000_000_000L
        val target = start + 4_000
        val lookedUp = CountDownLatch(1)
        MockWebServer().use { server ->
            server.dispatcher = object : Dispatcher() {
                override fun dispatch(request: RecordedRequest): MockResponse {
                    val url = request.requestUrl!!
                    return when (url.encodedPath) {
                        "/api/chronology/ranges" -> MockResponse().setBody("""{"timezone":{"id":"UTC"},"items":{}}""")
                        "/api/chronology/playback" -> {
                            val time = Instant.parse(url.queryParameter("ts")).toEpochMilli()
                            if (time == target && url.queryParameter("camera_id") == "61") lookedUp.countDown()
                            if (time in start until start + 30_000) MockResponse().setBody(
                                """{"camera_id":61,"has_video":true,"segment_id":400,"archive_root_id":"fixture","duration_sec":30,"offset_sec":${(time-start)/1000.0},"mime_type":"video/mp4"}""")
                            else MockResponse().setBody("""{"has_video":false}""")
                        }
                        "/api/chronology/media-token" -> MockResponse().setBody("""{"media_token":"fixture-media","expires_in":300}""")
                        "/api/chronology/file" -> {
                            val range = Regex("bytes=(\\d+)-(\\d*)").matchEntire(request.getHeader("Range").orEmpty())
                            val from = range?.groupValues?.get(1)?.toInt() ?: 0
                            val to = range?.groupValues?.get(2)?.toIntOrNull()?.coerceAtMost(media.lastIndex) ?: media.lastIndex
                            if (from > media.lastIndex) MockResponse().setResponseCode(416)
                            else MockResponse().setResponseCode(if (range == null) 200 else 206)
                                .setHeader("Content-Type", "video/mp4").setHeader("Accept-Ranges", "bytes")
                                .setHeader("Content-Range", "bytes $from-$to/${media.size}")
                                .setBody(Buffer().write(media.copyOfRange(from, to + 1)))
                        }
                        else -> MockResponse().setResponseCode(404)
                    }
                }
            }
            server.start()
            val api = NasApi(ServerAddress.parse(server.url("/").toString())).apply { useSession("fixture") }
            lateinit var controller: ChronologyController
            var showing by mutableStateOf(true)
            compose.setContent {
                if (showing) {
                    val context = LocalContext.current
                    controller = remember {
                        ChronologyController(context, ChronologyApi(api), start - 700_000, initialZone = ZoneOffset.UTC).apply {
                            foreground(false)
                            openEventRecording(61, target)
                            select(listOf(61)) // Compose can subsequently publish the same selection.
                            check(state.value.position == target && state.value.wantsPlay)
                        }
                    }
                    val state by controller.state.collectAsStateWithLifecycle()
                    LaunchedEffect(controller) { controller.foreground(true) }
                    DisposableEffect(controller) { onDispose { controller.close() } }
                    KMVMSTheme { TimelineFullscreen(controller, state, 61, cameraName = "Fixture") {} }
                }
            }
            try {
                assertTrue("archive lookup uses the requested camera and instant", lookedUp.await(4, TimeUnit.SECONDS))
                val deadline = System.nanoTime() + 12_000_000_000
                while (controller.state.value.position < target + 450 && System.nanoTime() < deadline) Thread.sleep(30)
                compose.runOnIdle {
                    val state = controller.state.value
                    val track = controller.track(61)!!
                    assertTrue("playback advances from the event: wants=${state.wantsPlay}; running=${state.running}; sample=${track.sample()}; media position=${track.player.currentPosition}",
                        state.position >= target + 450)
                    assertTrue(controller.track(61)!!.player.isPlaying)
                    controller.play(false)
                    controller.seek(target + 2_000)
                    assertFalse("ordinary seeks keep the pause", controller.state.value.wantsPlay)
                }
            } finally { compose.runOnIdle { showing = false } }
        }
    }

    @Test fun fiveCamerasReachTheServerBeforeTheFirstAnswerAndEmptyTracksDoNotBlockPlayback() {
        val entered = CountDownLatch(5); val release = CountDownLatch(1)
        val instrumentation = InstrumentationRegistry.getInstrumentation()
        MockWebServer().use { server ->
            server.dispatcher = object : Dispatcher() {
                override fun dispatch(request: RecordedRequest): MockResponse {
                    val url = request.requestUrl!!
                    return when (url.encodedPath) {
                        "/api/chronology/ranges" -> MockResponse().setBody("""{"timezone":{"id":"UTC"},"items":{}}""")
                        "/api/chronology/playback" -> {
                            entered.countDown()
                            check(release.await(5, TimeUnit.SECONDS))
                            MockResponse().setBody("""{"camera_id":${url.queryParameter("camera_id")},"has_video":false,"availability_status":"no_recording"}""")
                        }
                        else -> MockResponse().setResponseCode(404)
                    }
                }
            }
            server.start()
            val api = NasApi(ServerAddress.parse(server.url("/").toString())).apply { useSession("fixture") }
            lateinit var controller: ChronologyController
            instrumentation.runOnMainSync {
                controller = ChronologyController(instrumentation.targetContext, ChronologyApi(api),
                    initialPosition = 1_700_000_000_000, initialZone = ZoneOffset.UTC)
                controller.select((1L..5L).toList()); controller.play(true)
            }
            try {
                assertTrue("all five lookups must reach HTTP without waiting for a three-wide batch", entered.await(4, TimeUnit.SECONDS))
                release.countDown()
                val deadline = System.nanoTime() + 4_000_000_000
                while (controller.state.value.phases.values.count { it == TimelinePhase.EMPTY } != 5 && System.nanoTime() < deadline) Thread.sleep(20)
                assertEquals(5, controller.state.value.phases.values.count { it == TimelinePhase.EMPTY })
                assertTrue(controller.state.value.running)
                assertTrue(controller.state.value.waiting.isEmpty())
            } finally {
                release.countDown()
                instrumentation.runOnMainSync { controller.close() }
            }
        }
    }
}
