package ru.kmvms.mobile

import android.Manifest
import android.app.Notification
import android.app.NotificationManager
import android.content.Context
import android.graphics.Bitmap
import android.os.Build
import android.os.SystemClock
import androidx.test.ext.junit.runners.AndroidJUnit4
import androidx.test.platform.app.InstrumentationRegistry
import androidx.work.WorkManager
import kotlinx.coroutines.delay
import kotlinx.coroutines.runBlocking
import okhttp3.mockwebserver.Dispatcher
import okhttp3.mockwebserver.MockResponse
import okhttp3.mockwebserver.MockWebServer
import okhttp3.mockwebserver.RecordedRequest
import okio.Buffer
import org.junit.Assert.*
import org.junit.Test
import org.junit.runner.RunWith
import ru.kmvms.mobile.data.ProfileVault
import ru.kmvms.mobile.data.ServerProfile
import ru.kmvms.mobile.diagnostics.AppDiagnostics
import ru.kmvms.mobile.events.CameraEventKind
import ru.kmvms.mobile.events.EventFrameCache
import ru.kmvms.mobile.push.EventPreviewWorker
import ru.kmvms.mobile.push.MobileNotifications
import ru.kmvms.mobile.push.PushEnvelope
import ru.kmvms.mobile.push.PushPhotoSignals
import ru.kmvms.mobile.push.PushStore
import ru.kmvms.mobile.push.postPushFirst
import java.io.ByteArrayOutputStream
import java.time.Instant
import java.util.UUID
import java.util.concurrent.TimeUnit

/** Real Android notifications and one-time scheduler, with a controlled NAS image endpoint. */
@RunWith(AndroidJUnit4::class)
class PushFrameRaceTest {
    private val instrumentation = InstrumentationRegistry.getInstrumentation()
    private val context = instrumentation.targetContext
    private val manager get() = context.getSystemService(NotificationManager::class.java)
    private val vault get() = ProfileVault(context)
    private fun allowNotifications() {
        if (Build.VERSION.SDK_INT >= 33) instrumentation.uiAutomation.grantRuntimePermission(context.packageName, Manifest.permission.POST_NOTIFICATIONS)
    }
    private fun event(previewReady: Boolean? = false) = PushEnvelope(
        UUID.randomUUID().toString(), 7, "Camera fixture", CameraEventKind.MOTION, Instant.now(),
        preview = true, previewReady = previewReady,
    )
    private fun profile(server: MockWebServer) =
        ServerProfile(UUID.randomUUID().toString(), "NAS fixture", server.url("/").toString(), "fixture")
    private fun jpeg() = ByteArrayOutputStream().use { output ->
        val source = Bitmap.createBitmap(160, 90, Bitmap.Config.ARGB_8888)
        source.eraseColor(0xff41747b.toInt())
        source.compress(Bitmap.CompressFormat.JPEG, 90, output)
        source.recycle()
        output.toByteArray()
    }
    private fun photoResponse(bytes: ByteArray) =
        MockResponse().setHeader("Content-Type", "image/jpeg").setBody(Buffer().write(bytes))
    private fun card(profile: ServerProfile, event: PushEnvelope) =
        manager.activeNotifications.firstOrNull { it.tag == "${profile.id}:${event.eventId}" }
    private fun hasPicture(notification: Notification?) =
        notification?.extras?.getString(Notification.EXTRA_TEMPLATE).orEmpty().endsWith("BigPictureStyle")

    private suspend fun await(description: String, budget: Long = 12_000, ready: () -> Boolean) {
        val notAfter = SystemClock.elapsedRealtime() + budget
        while (!ready() && SystemClock.elapsedRealtime() < notAfter) delay(35)
        assertTrue(description, ready())
    }

    @Test fun oldAlertsCollapseIntoOneQuietCardAndDoNotRequestImages() = runBlocking {
        allowNotifications()
        MockWebServer().use { server ->
            val profile = profile(server)
            val late = event(true).copy(occurred = Instant.now().minusSeconds(610))
            val key = "${profile.id}:missed"
            try {
                assertFalse(MobileNotifications.show(context, profile, late))
                MobileNotifications.missed(context, profile, setOf(late.eventId, UUID.randomUUID().toString()))
                MobileNotifications.missed(context, profile, setOf(late.eventId))
                await("summary count") {
                    manager.activeNotifications.singleOrNull { it.tag == key }?.notification?.number == 2
                }
                val summary = manager.activeNotifications.single { it.tag == key }.notification
                assertNull(manager.getNotificationChannel(summary.channelId).sound)
                assertFalse(manager.getNotificationChannel(summary.channelId).shouldVibrate())
                assertNotNull(summary.contentIntent)
                assertNull(card(profile, late))
                assertFalse(MobileNotifications.awaitingPhoto(context, profile.id, late.eventId))
                val current = event(true)
                assertTrue(MobileNotifications.show(context, profile, current))
                await("normal alert") { card(profile, current) != null }
                assertEquals(MobileNotifications.CHANNEL, card(profile, current)!!.notification.channelId)
            } finally { MobileNotifications.clear(context, profile.id) }
        }
    }

    @Test fun allReadinessHintsPostTheCardBeforeSchedulingAnyFetch() {
        for (hint in listOf(false, null, true)) {
            val steps = mutableListOf<String>()
            postPushFirst(event(hint), cached = { null }, post = { assertNull(it); steps += "alert"; true },
                deferPhoto = { steps += "late work" })
            assertEquals(listOf("alert", "late work"), steps)
            postPushFirst(event(hint), cached = { null }, post = { false },
                deferPhoto = { fail("a suppressed or duplicate card has no photo job") })
        }
    }

    @Test fun cachedImageIsUsedOnFirstPostWithoutSchedulingWork() {
        val picture = Bitmap.createBitmap(16, 16, Bitmap.Config.ARGB_8888)
        try {
            var posted = false
            postPushFirst(event(true), cached = { picture },
                post={ assertSame(picture,it);posted=true;true },deferPhoto={fail("photo already attached")})
            assertTrue(posted)
        } finally { picture.recycle() }
    }

    @Test fun nasReadyImageDoesNotHoldTheFirstCardWhileAndroidFetchesIt() = runBlocking {
        allowNotifications()
        MockWebServer().use { server ->
            val profile = profile(server)
            val event = event(true)
            vault.save(profile, "fixture-password", "fixture-access")
            val binding = PushStore(context).begin(profile.id, "fixture-public")
            server.enqueue(photoResponse(jpeg()).setHeadersDelay(1300, TimeUnit.MILLISECONDS))
            try {
                postPushFirst(event, cached = { null }, post = { MobileNotifications.show(context, profile, event, it) },
                    deferPhoto = { EventPreviewWorker.enqueue(context, profile.id, binding.instance, event) })
                await("the card must be posted while the remote image is not loaded", 1000) { card(profile, event) != null }
                val original = card(profile, event)!!
                assertFalse(hasPicture(original.notification))
                assertNotNull("ready image worker must try the NAS", server.takeRequest(8, TimeUnit.SECONDS))
                await("ready image must enrich the existing card") { hasPicture(card(profile, event)?.notification) }
                val withImage = card(profile, event)!!
                assertEquals(original.key, withImage.key)
                assertTrue(withImage.notification.flags and Notification.FLAG_ONLY_ALERT_ONCE != 0)
                assertEquals(1, server.requestCount)
            } finally {
                MobileNotifications.clear(context, profile.id)
                EventFrameCache.clear(context, profile.id)
                vault.remove(profile.id)
            }
        }
    }

    @Test fun readySignalsDoNotCreateCardsAndStillWorkWhenDeliveredBeforeText() = runBlocking {
        allowNotifications()
        MockWebServer().use { server ->
            val profile = profile(server)
            val early = event().copy(previewUpdate = true, occurred = Instant.now().minusSeconds(90))
            val gone = event().copy(previewUpdate = true)
            val bytes = jpeg()
            server.dispatcher = object : Dispatcher() {
                override fun dispatch(request: RecordedRequest): MockResponse =
                    if (request.path == "/api/camera-events/${early.eventId}/snapshot") photoResponse(bytes)
                    else MockResponse().setResponseCode(404)
            }
            vault.save(profile, "fixture-password", "fixture-access")
            val binding = PushStore(context).begin(profile.id, "fixture-public")
            fun ready(event: PushEnvelope) {
                PushPhotoSignals.remember(context, profile.id, binding.instance, event.eventId)
                EventPreviewWorker.enqueueReady(context, profile.id, binding.instance, event.eventId)
            }
            try {
                ready(early)
                delay(500)
                assertNull(card(profile, early))
                assertEquals(0, server.requestCount)
                assertTrue(MobileNotifications.show(context, profile, early))
                await("text card") { card(profile, early) != null }
                val original = card(profile, early)!!
                assertTrue(PushPhotoSignals.has(context, profile.id, binding.instance, early.eventId))
                EventPreviewWorker.enqueueReady(context, profile.id, binding.instance, early.eventId, cardJustPosted = true)
                await("the ready signal enriches that same card") { hasPicture(card(profile, early)?.notification) }
                val photo = card(profile, early)!!
                assertEquals(original.key, photo.key)
                assertTrue(photo.notification.flags and Notification.FLAG_ONLY_ALERT_ONCE != 0)
                assertEquals(2, photo.notification.actions.size)

                assertTrue(MobileNotifications.show(context, profile, gone))
                await("text card to dismiss") { card(profile, gone) != null }
                manager.cancel("${profile.id}:${gone.eventId}", 1)
                await("dismissed card has gone") { card(profile, gone) == null }
                ready(gone)
                delay(500)
                assertNull(card(profile, gone))
                assertEquals(1, server.requestCount)
            } finally {
                MobileNotifications.clear(context, profile.id)
                PushPhotoSignals.clear(context, profile.id)
                EventFrameCache.clear(context, profile.id)
                vault.remove(profile.id)
            }
        }
    }

    @Test fun fivePendingFramesArriveLaterOnTheSameFiveCards() = runBlocking {
        allowNotifications()
        MockWebServer().use { server ->
            val profile = profile(server)
            val events = List(5) { event() }
            val bytes = jpeg()
            val readyAt = SystemClock.elapsedRealtime() + 2200
            val eventPaths = events.map { "/api/camera-events/${it.eventId}/snapshot" }.toSet()
            server.dispatcher = object : Dispatcher() {
                override fun dispatch(request: RecordedRequest): MockResponse {
                    if (request.path !in eventPaths) return MockResponse().setResponseCode(403)
                    if (SystemClock.elapsedRealtime() < readyAt) return MockResponse().setResponseCode(404)
                    return photoResponse(bytes)
                }
            }
            vault.save(profile,"fixture-password","fixture-access")
            val binding = PushStore(context).begin(profile.id,"fixture-public")
            try {
                val initial = mutableMapOf<String, String>()
                for (event in events) {
                    postPushFirst(event, cached = { null },
                        post={ MobileNotifications.show(context, profile, event, it) },
                        deferPhoto={ EventPreviewWorker.enqueue(context, profile.id, binding.instance, event) })
                    await("initial text notice must already be present", 1400) { card(profile,event) != null }
                    val first=card(profile,event)!!
                    assertFalse(hasPicture(first.notification))
                    initial[event.eventId]=first.key
                    delay(120)
                }
                await("late photos must enrich all five original cards") { events.all { hasPicture(card(profile,it)?.notification) } }
                assertEquals(5, manager.activeNotifications.count { it.tag?.startsWith(profile.id + ":") == true })
                for(event in events) {
                    val same=card(profile,event)!!
                    assertEquals(initial[event.eventId],same.key)
                    assertEquals(2,same.notification.actions.size)
                    assertTrue(same.notification.flags and Notification.FLAG_ONLY_ALERT_ONCE != 0)
                    assertEquals(Notification.VISIBILITY_PRIVATE,same.notification.visibility)
                }
            } finally {
                MobileNotifications.clear(context,profile.id)
                EventFrameCache.clear(context,profile.id)
                vault.remove(profile.id)
            }
        }
    }

    @Test fun slowBodyAfterHttp200GetsOneFullRecoveryAndNoNewAlert() = runBlocking {
        allowNotifications()
        MockWebServer().use { server ->
            val profile = profile(server)
            val event = event(true)
            val bytes = jpeg()
            vault.save(profile, "fixture-password", "fixture-access")
            val binding = PushStore(context).begin(profile.id, "fixture-public")
            repeat(3) { server.enqueue(photoResponse(bytes).setBodyDelay(3800, TimeUnit.MILLISECONDS)) }
            try {
                assertTrue(MobileNotifications.show(context, profile, event))
                EventPreviewWorker.enqueue(context, profile.id, binding.instance, event)
                await("visible before any JPEG", 1200) { card(profile, event) != null }
                val key = card(profile, event)!!.key
                assertFalse(hasPicture(card(profile, event)?.notification))
                await("the slow JPEG must update the original card", 21_000) {
                    hasPicture(card(profile, event)?.notification)
                }
                val updated = card(profile, event)!!
                assertEquals(key, updated.key)
                assertTrue(updated.notification.flags and Notification.FLAG_ONLY_ALERT_ONCE != 0)
                assertEquals(3, server.requestCount)
                val journal = AppDiagnostics.snapshot(context).getJSONArray("journal")
                val entries = (0 until journal.length()).map { journal.getJSONObject(it) }
                    .filter { it.optString("event") == event.eventId }
                val attempts = entries.filter { it.getString("code") == "PUSH_PHOTO_ATTEMPT" }.map { it.getJSONObject("photo") }
                assertEquals(listOf(3200, 3200, 9000), attempts.map { it.getInt("budget_ms") })
                assertTrue(attempts.all { it.getInt("http") == 200 })
                assertTrue(attempts.take(2).all { it.getString("stage") == "BODY" && it.getString("result") == "TIMEOUT" })
                assertEquals("OK", attempts.last().getString("result"))
                assertEquals(bytes.size, attempts.last().getInt("bytes"))
                assertTrue(attempts.last().getInt("body_ms") >= 3500)
                assertTrue(entries.any { it.getString("code") == "PUSH_PREVIEW_ATTACHED" })
                assertFalse(entries.toString().contains("fixture-access"))
            } finally {
                MobileNotifications.clear(context, profile.id)
                EventFrameCache.clear(context, profile.id)
                vault.remove(profile.id)
            }
        }
    }

    @Test fun noRetryOnDeniedOrInvalidImages() = runBlocking {
        allowNotifications()
        MockWebServer().use { server ->
            val profile = profile(server)
            vault.save(profile, "fixture-password", "fixture-access")
            val binding = PushStore(context).begin(profile.id, "fixture-public")
            server.enqueue(MockResponse().setResponseCode(403))
            server.enqueue(photoResponse(byteArrayOf(1, 2, 3)))
            server.enqueue(photoResponse(ByteArray(128 * 1024 + 1)))
            try {
                repeat(3) { index ->
                    val event = event(true)
                    assertTrue(MobileNotifications.show(context, profile, event))
                    EventPreviewWorker.enqueue(context, profile.id, binding.instance, event)
                    await("worker must stop on permanent failure") {
                        WorkManager.getInstance(context)
                            .getWorkInfosForUniqueWork("push-frame:${profile.id}:${event.eventId}").get(1, TimeUnit.SECONDS)
                            .any { it.state.isFinished }
                    }
                    assertEquals(index + 1, server.requestCount)
                    assertFalse(hasPicture(card(profile, event)?.notification))
                }
            } finally {
                MobileNotifications.clear(context, profile.id)
                EventFrameCache.clear(context, profile.id)
                vault.remove(profile.id)
            }
        }
    }

    @Test fun cardDismissedDuringDownloadIsNeverRecreated() = runBlocking {
        allowNotifications()
        MockWebServer().use { server ->
            val profile = profile(server)
            val event = event()
            vault.save(profile,"fixture-password","fixture-access")
            val binding = PushStore(context).begin(profile.id,"fixture-public")
            server.enqueue(photoResponse(jpeg()).setHeadersDelay(1600,TimeUnit.MILLISECONDS))
            try {
                assertTrue(MobileNotifications.show(context,profile,event))
                await("initial notification") { card(profile,event)!=null }
                EventPreviewWorker.enqueue(context,profile.id,binding.instance,event)
                assertNotNull("real scheduler must begin fetching",server.takeRequest(8,TimeUnit.SECONDS))
                MobileNotifications.clear(context,profile.id)
                await("dismissal reaches OS") { card(profile,event)==null }
                val work=WorkManager.getInstance(context)
                await("photo job completes after dismissal") {
                    work.getWorkInfosForUniqueWork("push-frame:${profile.id}:${event.eventId}").get(1,TimeUnit.SECONDS)
                        .any { it.state.isFinished }
                }
                assertNull(card(profile,event))
            } finally {
                MobileNotifications.clear(context,profile.id)
                EventFrameCache.clear(context,profile.id)
                vault.remove(profile.id)
            }
        }
    }

    @Suppress("DEPRECATION")
    @Test fun huaweiLatePhotoKeepsTheSamePrivateCardAndActions() = runBlocking {
        allowNotifications()
        val profile = ServerProfile(UUID.randomUUID().toString(),"NAS fixture","http://192.0.2.1","fixture")
        val event = event()
        val picture = Bitmap.createBitmap(64,36,Bitmap.Config.ARGB_8888)
        try {
            assertTrue(MobileNotifications.show(context,profile,event,manufacturer="HUAWEI"))
            await("initial Huawei card") { card(profile,event)!=null }
            val text=card(profile,event)!!
            assertTrue(MobileNotifications.attachPhoto(context,profile.id,event.eventId,picture,"HUAWEI"))
            await("photo in the expanded Huawei layout") { card(profile,event)?.notification?.bigContentView!=null }
            val same=card(profile,event)!!
            assertEquals(text.key,same.key)
            assertTrue(same.notification.extras.getBoolean("ru.kmvms.mobile.push.frame_attached"))
            assertEquals(text.notification.actions.map { it.title.toString() }, same.notification.actions.map { it.title.toString() })
            assertEquals(text.notification.contentIntent, same.notification.contentIntent)
            assertEquals(text.notification.group,same.notification.group)
            assertTrue(same.notification.flags and Notification.FLAG_ONLY_ALERT_ONCE != 0)
            assertFalse(MobileNotifications.attachPhoto(context,profile.id,event.eventId,picture,"HUAWEI"))
        } finally {
            MobileNotifications.clear(context,profile.id)
            picture.recycle()
        }
    }
}
