package ru.kmvms.mobile.ui

import androidx.compose.runtime.saveable.SaverScope
import org.junit.Assert.*
import org.junit.Test
import ru.kmvms.mobile.events.MobileVideoRequest

class VideoRequestStateTest {
    private val scope=object:SaverScope { override fun canBeSaved(value:Any)=true }
    @Test fun eventOriginAndPreviewModeSurviveActivityRecreationWithoutChangingArchiveLaunches() {
        val requests=listOf(MobileVideoRequest(1,"Panorama",returnToEvents=true),
            MobileVideoRequest(2,"PTZ",singleCamera=true),MobileVideoRequest(3,"Gate",archiveTime=1_700_000_000_000,
                archivePlaybackRef="segment:17:root:fixture"))
        requests.forEach { request ->
            val saved=with(videoRequestSaver) { scope.save(request) }
            assertEquals(request,videoRequestSaver.restore(requireNotNull(saved)))
        }
        val old=listOf<Any>(1L,"Panorama",-1L,"old-key",false)
        assertFalse(videoRequestSaver.restore(old)!!.returnToEvents)
        assertNull(videoRequestSaver.restore(old)!!.archivePlaybackRef)
    }

    @Test fun archiveHandoffCannotFocusLiveOrOverwriteTheOrdinaryTimelineState() {
        val archive = MobileVideoRequest(7, "Gate", archiveTime = 1_700_000_000_000)
        val live = MobileVideoRequest(7, "Gate", returnToEvents = true)
        assertEquals(Section.CHRONOLOGY, archive.destination)
        assertEquals(Section.LIVE, live.destination)
        assertNull(archive.forSection(Section.LIVE))
        assertNull(live.forSection(Section.CHRONOLOGY))
        assertEquals(videoScreenStateKey("nas", Section.LIVE), videoScreenStateKey("nas", Section.LIVE, archive))
        assertNotEquals(videoScreenStateKey("nas", Section.CHRONOLOGY),
            videoScreenStateKey("nas", Section.CHRONOLOGY, archive))
        assertEquals(archive, archive.forSection(Section.CHRONOLOGY))
        assertEquals(live, live.forSection(Section.LIVE))
    }
}
