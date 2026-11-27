package ru.kmvms.mobile.events

import kotlinx.coroutines.runBlocking
import okhttp3.mockwebserver.MockResponse
import okhttp3.mockwebserver.MockWebServer
import org.junit.Assert.*
import org.json.JSONObject
import org.junit.Test
import ru.kmvms.mobile.core.EventAction
import ru.kmvms.mobile.core.ServerAddress
import ru.kmvms.mobile.data.NasApi
import java.time.Instant
import java.time.ZoneId
import ru.kmvms.mobile.chronology.ChronologyApi
import ru.kmvms.mobile.chronology.TimelineLookup

class EventVideoNavigationTest {
    private val occurred = Instant.parse("2026-11-14T10:00:00Z")
    private val event = CameraEvent("de5d0fb2-f7f4-4f0b-817a-94a4a567f746", 3, "Fixture", CameraEventKind.MOTION,
        emptySet(), occurred, false, false, false)
    private val zone = ZoneId.of("Asia/Yekaterinburg")
    private fun navigator(server: MockWebServer) = EventVideoNavigation(NasApi(ServerAddress.parse(server.url("/").toString())).apply { useSession("fixture") })
    private fun evidence(state: String, start: Instant? = null, time: Instant = occurred, ref: String? = null) = MockResponse().setBody(JSONObject()
        .put("event", JSONObject().put("id", event.id).put("camera_id", 3).put("camera_name", "Fixture")
            .put("kind", "motion").put("occurred_at", time.toString()))
        .put("archive_target_version", 1)
        .put("archive", JSONObject().put("state", state).also {
            if (start != null) it.put("camera_id", 3).put("timestamp_utc", start.toString())
            if (ref != null) it.put("playback_ref", ref)
        }).toString())

    @Test fun explicitLiveAuthorizesThatCameraEvenWhenTheEventIsOld() = runBlocking {
        MockWebServer().use { server ->
            server.enqueue(MockResponse().setBody("""{"camera_id":3,"url":"/live?camera_event=fixture"}"""))
            val result = navigator(server).open(event, EventAction.LIVE, zone, occurred.plusSeconds(10_000))
            assertEquals(3L, result.request!!.cameraId)
            assertNull(result.request!!.archiveTime)
            assertTrue(result.request!!.returnToEvents)
            assertTrue(server.takeRequest().path!!.endsWith("/target?mode=live"))
        }
    }

    @Test fun anAvailableRecordingOpensWithFiveSecondPrerollInTheNasTimezone() = runBlocking {
        MockWebServer().use { server ->
            server.enqueue(evidence("ready", occurred.minusSeconds(5)))
            val result = navigator(server).open(event, EventAction.RECORDING, zone, occurred.plusSeconds(10_000))
            assertEquals(occurred.minusSeconds(5).toEpochMilli(), result.request!!.archiveTime)
            assertFalse(result.request!!.returnToEvents)
            assertTrue(server.takeRequest().path!!.endsWith("/evidence"))
        }
    }

    @Test fun eventToFreshChronologyPlayerKeepsFourteenOhFiveInsteadOfNineOhFive() = runBlocking {
        MockWebServer().use { server ->
            val api = NasApi(ServerAddress.parse(server.url("/").toString())).apply { useSession("fixture") }
            val occurrence = Instant.parse("2026-11-16T09:05:00Z")
            val reference = "segment:9:root:root"
            val video = """{"camera_id":3,"has_video":true,"segment_id":9,"archive_root_id":"root","offset_sec":5,"duration_sec":60,"playback_ref":"$reference"}"""
            server.enqueue(evidence("ready", occurrence.minusSeconds(5), time=occurrence, ref=reference))
            val request = EventVideoNavigation(api).open(event.copy(occurred=occurrence),EventAction.RECORDING,zone,occurrence.plusSeconds(600)).request!!
            assertTrue(server.takeRequest().path!!.endsWith("/evidence"))
            server.enqueue(MockResponse().setBody(video))
            assertEquals(reference, request.archivePlaybackRef)
            val chronology = ChronologyApi(api)
            val source = (chronology.resolve(request.cameraId, request.archiveTime!!, request.archivePlaybackRef) as TimelineLookup.Video).source
            val lookup = server.takeRequest().requestUrl!!
            assertEquals("2026-11-16T09:04:55Z", lookup.queryParameter("ts"))
            assertEquals(reference, lookup.queryParameter("playback_ref"))
            assertEquals(occurrence.minusSeconds(10).toEpochMilli(),source.start)
            assertEquals(5_000L,request.archiveTime!!-source.start)
            server.enqueue(MockResponse().setBody("""{"has_video":false}"""))
            chronology.resolve(request.cameraId, request.archiveTime!! + 90_000L)
            assertNull(server.takeRequest().requestUrl!!.queryParameter("playback_ref"))
        }
    }

    @Test fun missingOldArchiveDoesNotSilentlyShowCurrentVideo() = runBlocking {
        MockWebServer().use { server ->
            server.enqueue(evidence("unavailable"))
            val result = navigator(server).open(event, EventAction.RECORDING, zone, occurred.plusSeconds(10_000))
            assertNull(result.request)
            assertEquals(1, server.requestCount)
        }
    }

    @Test fun aiRequiresExactArchiveProofAndUsesItsUtcOffset() = runBlocking {
        MockWebServer().use { server ->
            val ai = JSONObject().put("condition", "exit").put("rule_name", "Gate")
            val row = JSONObject().put("id", event.id).put("camera_id", 3).put("camera_name", "Fixture")
                .put("kind", "intrusion").put("occurred_at", occurred.toString()).put("ai", ai)
            val body = JSONObject().put("event", row)
            val aiEvent = CameraEvent.from(row, zone)
            server.enqueue(MockResponse().setBody(body.put("archive", JSONObject().put("state", "unavailable")).toString()))
            assertNull(navigator(server).open(aiEvent, EventAction.RECORDING, zone, occurred.plusSeconds(240)).request)
            assertEquals("/api/camera-events/${event.id}/evidence", server.takeRequest().path)
            val start = occurred.minusSeconds(2)
            server.enqueue(MockResponse().setBody(body.put("archive", JSONObject().put("state", "ready")
                .put("camera_id", 3).put("timestamp_utc", start.toString())).toString()))
            assertEquals(start.toEpochMilli(),
                navigator(server).open(aiEvent, EventAction.RECORDING, zone, occurred.plusSeconds(240)).request?.archiveTime)
            assertEquals(2, server.requestCount)
        }
    }

    @Test fun freshPendingArchiveRetainsItsStatusRatherThanSwitchingToLive() = runBlocking {
        MockWebServer().use { server ->
            server.enqueue(evidence("pending"))
            val result = navigator(server).open(event, EventAction.RECORDING, zone, occurred.plusSeconds(10))
            assertNull(result.request)
            assertEquals(EventArchiveState.PENDING, result.archiveState)
            assertEquals(1, server.requestCount)
        }
    }

    @Test fun recordingActionFromPushUsesProvedLateStart() = runBlocking {
        MockWebServer().use { server ->
            val start = occurred.plusSeconds(3)
            server.enqueue(evidence("ready", start))
            val target = navigator(server).open(event, EventAction.RECORDING, zone, occurred.plusSeconds(20), fromPush = true)
            assertEquals(start.toEpochMilli(), target.request?.archiveTime)
            assertTrue(server.takeRequest().path!!.endsWith("/evidence"))
        }
    }

    @Test fun oldNasFallbackOnlyUsesAFileCoveringTheEvent() = runBlocking {
        MockWebServer().use { server ->
            server.enqueue(MockResponse().setResponseCode(404))
            server.enqueue(MockResponse().setBody("""{"camera_id":3,"has_video":true,"segment_id":9,"archive_root_id":"root","offset_sec":2,"duration_sec":60}"""))
            val target = navigator(server).open(event, EventAction.RECORDING, zone, occurred.plusSeconds(20))
            assertEquals(occurred.minusSeconds(2).toEpochMilli(), target.request?.archiveTime)
            assertTrue(server.takeRequest().path!!.endsWith("/evidence"))
            assertEquals(occurred.toString(), server.takeRequest().requestUrl!!.queryParameter("ts"))
        }
    }

    @Test fun deletedRecordingDoesNotSilentlySwitchToLive() = runBlocking {
        MockWebServer().use { server ->
            server.enqueue(evidence("deleted"))
            val result = navigator(server).open(event, EventAction.RECORDING, zone, occurred.plusSeconds(10))
            assertNull(result.request)
            assertEquals(EventArchiveState.DELETED, result.archiveState)
            assertFalse(result.liveFallback)
            assertEquals(1, server.requestCount)
        }
    }
}
