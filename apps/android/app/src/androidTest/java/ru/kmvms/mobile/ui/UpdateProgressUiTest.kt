package ru.kmvms.mobile.ui

import android.graphics.Bitmap
import androidx.compose.foundation.background
import androidx.compose.foundation.layout.*
import androidx.compose.runtime.*
import androidx.compose.ui.Modifier
import androidx.compose.ui.graphics.asAndroidBitmap
import androidx.compose.ui.semantics.ProgressBarRangeInfo
import androidx.compose.ui.test.*
import androidx.compose.ui.test.junit4.createComposeRule
import androidx.compose.ui.unit.dp
import androidx.test.ext.junit.runners.AndroidJUnit4
import androidx.test.platform.app.InstrumentationRegistry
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
import ru.kmvms.mobile.core.ServerAddress
import ru.kmvms.mobile.data.NasApi
import ru.kmvms.mobile.server.*
import ru.kmvms.mobile.ui.server.NasUpdateOperation
import ru.kmvms.mobile.ui.server.NasUpdatesScreen
import ru.kmvms.mobile.update.*
import java.io.File
import java.util.UUID
import java.util.concurrent.CopyOnWriteArrayList
import java.util.concurrent.atomic.AtomicBoolean

@RunWith(AndroidJUnit4::class)
class UpdateProgressUiTest {
    @get:Rule val compose=createComposeRule()
    private val context get()=InstrumentationRegistry.getInstrumentation().targetContext
    private val release=AndroidRelease("0.8.3",803,"v0.9.19",1_000_000,"ab".repeat(32),"cd".repeat(32),26)

    @Test fun downloadingShowsRealBytesAndAChangingFilledBar() {
        var bytes by mutableLongStateOf(250_000)
        compose.setContent { KMVMSTheme {
            Column(Modifier.fillMaxSize().background(PageBackground).padding(16.dp)) {
                AppUpdateStatus(AppUpdateState(UpdatePhase.DOWNLOADING,release,bytes))
            }
        } }
        compose.onNodeWithTag("apk-transfer-percent").assertTextEquals("25%")
        compose.onNodeWithTag("apk-transfer-bytes").assertIsDisplayed()
        compose.onNodeWithTag("apk-transfer-bar").assertRangeInfoEquals(ProgressBarRangeInfo(0.25f,0f..1f))
        capture("apk-download-25")
        compose.runOnIdle { bytes=980_000 }
        compose.onNodeWithTag("apk-transfer-percent").assertTextEquals("98%")
        compose.onNodeWithTag("apk-transfer-bar").assertRangeInfoEquals(ProgressBarRangeInfo(0.98f,0f..1f))
        capture("apk-download-98")
    }

    @Test fun completedDownloadShowsVerificationNotAnUnfinishedTransfer() {
        compose.setContent { KMVMSTheme { AppUpdateStatus(AppUpdateState(UpdatePhase.VERIFYING,release,1_000_000)) } }
        compose.onNodeWithTag("apk-update-phase").assertTextEquals(context.getString(R.string.mobile_update_verifying))
        compose.onNodeWithTag("apk-transfer-percent").assertTextEquals("100%")
    }

    @Test fun anAcceptedAutomaticOfferKeepsItsProgressVisibleAndCanBeHidden() {
        var hidden=0
        compose.setContent { KMVMSTheme {
            AppUpdateOfferContent(AppUpdateState(UpdatePhase.DOWNLOADING,release,250_000,offer=true),true,{}, {hidden++})
        } }
        compose.onNodeWithTag("apk-transfer-percent").assertIsDisplayed().assertTextEquals("25%")
        compose.onNodeWithText(context.getString(R.string.mobile_update_download)).assertDoesNotExist()
        compose.onNodeWithText(context.getString(R.string.mobile_update_hide)).performClick()
        compose.runOnIdle { assertEquals(1,hidden) }
    }

    @Test fun nasShowsTheServerStageAndDetailsAndAcknowledgesTheStatusButton() {
        var state by mutableStateOf(NasUpdatesState(progress=progress("staging","building_images"),watching=true))
        var checks=0
        compose.setContent { KMVMSTheme {
            Column(Modifier.fillMaxSize().background(PageBackground).padding(16.dp)) {
                NasUpdateOperation(state,{checks++;state=state.copy(statusCheckedAt=1_700_000_000_000)}, {}, {})
            }
        } }
        compose.onNodeWithTag("nas-update-stage").assertTextEquals(context.getString(R.string.nas_step_count,2,5,context.getString(R.string.nas_step_preflight)))
        compose.onNodeWithTag("nas-update-detail").assertTextEquals(context.getString(R.string.nas_phase_build))
        compose.onNodeWithTag("nas-transfer-bar").assertDoesNotExist()
        compose.onNodeWithTag("nas-update-status-check").performClick()
        compose.onNodeWithTag("nas-update-receipt").assertIsDisplayed()
        compose.runOnIdle { assertEquals(1,checks) }
        capture("nas-building-components")
    }

    @Test fun onlyAVerifiedInstalledCommitShowsTheSuccessfulFinalResult() {
        var verified by mutableStateOf(true)
        compose.setContent { KMVMSTheme {
            Column(Modifier.fillMaxSize().background(PageBackground).padding(16.dp)) {
                NasUpdateOperation(NasUpdatesState(progress=progress("completed","completed",verified)),{}, {}, {})
            }
        } }
        compose.onNodeWithTag("nas-update-result").assertTextEquals(context.getString(R.string.operation_completed))
        nasUpdateStepOrder.forEach { compose.onNodeWithTag("nas-step-$it-completed").assertIsDisplayed() }
        capture("nas-verified-completion")
        compose.runOnIdle { verified=false }
        compose.onNodeWithTag("nas-update-result").assertTextEquals(context.getString(R.string.operation_unknown))
    }

    @Test fun aQueuedOperationStartsAtTheFirstStepNotAtVerification() {
        val queued=NasUpdateProgress(null,"queued",null,0,null,false,null,true,
            steps=nasUpdateStepOrder.map{NasUpdateStep(it,"pending")})
        compose.setContent { KMVMSTheme { NasUpdateOperation(NasUpdatesState(progress=queued),{}, {}, {}) } }
        compose.onNodeWithTag("nas-update-stage").assertTextEquals(context.getString(R.string.nas_step_count,1,5,
            context.getString(R.string.nas_step_request)))
    }

    @Test fun theActualInitialAcquirePhaseShowsDownloadNotAnUnconfirmedOutcome() {
        val initial=NasUpdateProgress.from(JSONObject("""{"status":"running","phase":"acquire","current_step":"acquire_source",
            "elapsed_seconds":8,"steps":[{"name":"request","status":"completed"},{"name":"preflight","status":"running"}]}"""))
        var state by mutableStateOf(NasUpdatesState(progress=initial,watching=true))
        compose.setContent { KMVMSTheme { NasUpdateOperation(state,{}, {}, {}) } }
        compose.onNodeWithTag("nas-update-result").assertTextEquals(context.getString(R.string.operation_running))
        compose.onNodeWithTag("nas-update-detail").assertTextEquals(context.getString(R.string.nas_phase_download))
        compose.onNodeWithText(context.getString(R.string.operation_unknown)).assertDoesNotExist()
        compose.runOnIdle { state=state.copy(progress=initial.copy(phase="next_server_phase",step="next_server_step")) }
        compose.onNodeWithTag("nas-update-detail").assertTextEquals(context.getString(R.string.nas_step_preflight))
        compose.runOnIdle { state=state.copy(progress=null,posting=true) }
        compose.onNodeWithTag("nas-update-detail").assertTextEquals(context.getString(R.string.nas_step_request))
    }

    @Test fun aSavedOldNasUpdateDoesNotLeaveTheUpdatedScreenLocked() {
        val namespace = UUID.randomUUID().toString()
        val stale = NasUpdateAttempt(UUID.randomUUID().toString(), NasUpdateCandidate("1.0.14", "e".repeat(40)))
        val installedCommit = "a".repeat(40)
        val nextCommit = "b".repeat(40)
        val posted = CopyOnWriteArrayList<JSONObject>()
        val checked = AtomicBoolean(false)
        val preferences=context.getSharedPreferences("nas_update_receipts",0)
        assertTrue(preferences.edit().putString(namespace,stale.json().toString()).commit())
        try { MockWebServer().use { server ->
            server.dispatcher=object:Dispatcher(){override fun dispatch(request:RecordedRequest):MockResponse {
                val payload=when(request.path) {
                    "/api/system/update/apply/status" ->
                        """{"status":"completed","target_version":"1.0.14","submission_id":"${stale.id}","commit_verified":false,"admission":{"authority":"inactive","active":false}}"""
                    "/api/system/update/check", "/api/system/update/status" -> {
                        if (request.method=="POST") checked.set(true)
                        """{"status":"update_available","can_apply_from_ui":true,"installed_release":{"version":"1.0.18","commit_sha":"$installedCommit","identity_validity":"valid","metadata_status":"complete"},"latest":{"version":"1.0.19","commit":"$nextCommit"}}"""
                    }
                    "/api/system/update/apply" -> {
                        val body=JSONObject(request.body.readUtf8())
                        posted.add(body)
                        """{"status":"queued","submission_id":"${body.getString("submission_id")}","target_version":"1.0.19","admission":{"authority":"active","active":true}}"""
                    }
                    else -> return MockResponse().setResponseCode(404)
                }
                return MockResponse().setBody(payload)
            }}
            val api=NasApi(ServerAddress.parse(server.url("/").toString())).apply{useSession("fixture")}
            compose.setContent { KMVMSTheme { NasUpdatesScreen(api,namespace,{}, {}) } }
            compose.waitUntil(10_000){checked.get() && !preferences.contains(namespace)}
            compose.onNodeWithTag("nas-update-check").assertIsEnabled()
            compose.onNodeWithTag("nas-update-apply").assertIsEnabled()
            compose.onNodeWithTag("nas-update-result").assertDoesNotExist()
            compose.onNodeWithText("1.0.19").assertIsDisplayed()
            assertTrue(posted.isEmpty())
            compose.onNodeWithTag("nas-update-apply").performClick()
            assertTrue(posted.isEmpty())
            compose.onNodeWithTag("confirm-nas-update").performClick()
            compose.waitUntil(10_000){posted.isNotEmpty()}
            assertEquals(nextCommit,posted.single().getString("expected_manifest_commit"))
            assertEquals("1.0.19",posted.single().getString("expected_manifest_version"))
            assertNotEquals(stale.id,posted.single().getString("submission_id"))
        }} finally { preferences.edit().remove(namespace).apply() }
    }

    private fun progress(status:String,phase:String,verified:Boolean=false):NasUpdateProgress {
        val payload=JSONObject().put("status",status).put("phase",phase).put("current_step",if(status=="completed")"commit_verification"else"preflight")
            .put("target_version","0.9.18").put("elapsed_seconds",281).put("commit_verified",verified).put("installed_commit","a".repeat(40))
        payload.put("steps",org.json.JSONArray(nasUpdateStepOrder.mapIndexed{index,name->JSONObject().put("name",name)
            .put("status",if(status=="completed"||index==0)"completed"else if(index==1)"running"else"pending")}))
        return NasUpdateProgress.from(payload)
    }

    private fun capture(name:String) {
        if(InstrumentationRegistry.getArguments().getString("captureUpdateUx")!="true")return
        val directory=File(context.getExternalFilesDir(null),"update-ux-20261115").apply{mkdirs()}
        val bitmap=compose.onRoot().captureToImage().asAndroidBitmap()
        File(directory,"$name.png").outputStream().use{bitmap.compress(Bitmap.CompressFormat.PNG,100,it)}
    }
}
