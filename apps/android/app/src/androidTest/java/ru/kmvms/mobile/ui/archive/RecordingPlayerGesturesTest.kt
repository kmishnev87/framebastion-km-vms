package ru.kmvms.mobile.ui.archive

import androidx.compose.ui.geometry.Offset
import androidx.compose.ui.semantics.SemanticsProperties
import androidx.compose.ui.test.*
import androidx.compose.ui.test.junit4.createComposeRule
import androidx.media3.common.util.UnstableApi
import androidx.test.ext.junit.runners.AndroidJUnit4
import androidx.test.platform.app.InstrumentationRegistry
import okhttp3.mockwebserver.Dispatcher
import okhttp3.mockwebserver.MockResponse
import okhttp3.mockwebserver.MockWebServer
import okhttp3.mockwebserver.RecordedRequest
import okio.Buffer
import org.junit.Rule
import org.junit.Test
import org.junit.runner.RunWith
import ru.kmvms.mobile.archive.Recording
import ru.kmvms.mobile.core.ServerAddress
import ru.kmvms.mobile.data.NasApi
import ru.kmvms.mobile.ui.KMVMSTheme

@UnstableApi
@RunWith(AndroidJUnit4::class)
class RecordingPlayerGesturesTest {
    @get:Rule val compose=createComposeRule()

    @Test fun controlsHideSingleTapShowsAndDoubleTapSkipsWithoutOpeningControls() = MockWebServer().use {server->
        // Same global index as finalized pre-event recordings from Recorder.
        val bytes=InstrumentationRegistry.getInstrumentation().context.assets.open("archive-indexed-fixture.mp4").use{it.readBytes()}
        server.dispatcher=object:Dispatcher() {
            override fun dispatch(request:RecordedRequest):MockResponse {
                if(request.path.orEmpty().startsWith("/api/recordings/media-token"))
                    return MockResponse().setBody("""{"media_token":"synthetic-lease","expires_in":300}""")
                val range=Regex("bytes=(\\d+)-(\\d*)").matchEntire(request.getHeader("Range").orEmpty())
                val first=range?.groupValues?.get(1)?.toIntOrNull() ?: 0
                if(first>=bytes.size) return MockResponse().setResponseCode(416)
                val end=range?.groupValues?.get(2)?.toIntOrNull()?.coerceAtMost(bytes.size-1) ?: (bytes.size-1)
                return MockResponse().setResponseCode(if(range==null) 200 else 206)
                    .setHeader("Content-Type","video/mp4").setHeader("Accept-Ranges","bytes")
                    .setHeader("Content-Range","bytes "+first+"-"+end+"/"+bytes.size)
                    .setBody(Buffer().write(bytes.copyOfRange(first,end+1)))
            }
        }
        val api=NasApi(ServerAddress.parse(server.url("/").toString())).apply{useSession("synthetic-archive")}
        val sample=Recording(8,null,null,2,"Sample","sample.mp4","",null,null,"video/mp4","1 KiB",true)
        compose.setContent {KMVMSTheme {RecordingPlayer(api,sample,0,{}, {}, {})}}
        compose.waitUntil(9_000){compose.onAllNodesWithTag("video-playing").fetchSemanticsNodes().isNotEmpty()}
        compose.mainClock.advanceTimeBy(5_500) // Run the 5 s visibility timer and fade in Compose's clock.
        compose.waitUntil(7_000){compose.onAllNodesWithTag("archive-controls").fetchSemanticsNodes().isEmpty()}
        fun video()=compose.onNodeWithTag("video-gesture-surface")
        video().performTouchInput{doubleClick(Offset(width*.75f,height*.4f))}
        compose.onNodeWithTag("archive-skip-feedback").assertTextContains("+10",substring=true)
        compose.onNodeWithTag("archive-controls").assertDoesNotExist()
        video().performTouchInput{click(Offset(width*.4f,height*.4f))}
        compose.waitUntil(2_000){compose.onAllNodesWithTag("archive-controls").fetchSemanticsNodes().isNotEmpty()}
        compose.onNodeWithTag("archive-play-pause").performClick()
        fun position()=compose.onNodeWithTag("archive-position").fetchSemanticsNode()
            .config[SemanticsProperties.Text].first().text.substringAfterLast(':').toInt()
        val advanced=position()
        check(advanced in 10..24) { "forward seek did not move the playhead: $advanced" }
        video().performTouchInput{doubleClick(Offset(width*.25f,height*.4f))}
        compose.onNodeWithTag("archive-skip-feedback").assertTextContains("−10",substring=true)
        compose.waitUntil(2_000){position() <= advanced-9}
        compose.onNodeWithTag("archive-seek").assertIsEnabled()
        compose.onNodeWithTag("archive-seek").performTouchInput{down(Offset(width*.3f,height*.5f));moveTo(Offset(width*.65f,height*.5f),100)}
        compose.onNodeWithTag("archive-scrub-time").assertExists()
        val target=compose.onNodeWithTag("archive-scrub-time").fetchSemanticsNode()
            .config[SemanticsProperties.Text].first().text.substringAfterLast(':').toInt()
        compose.onNodeWithTag("archive-seek").performTouchInput{up()}
        compose.waitUntil(2_000){kotlin.math.abs(position()-target)<=1}
        Unit
    }
}
