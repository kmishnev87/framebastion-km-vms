package ru.kmvms.mobile.update

import org.json.JSONArray
import org.json.JSONObject
import org.junit.Assert.*
import org.junit.Test
import ru.kmvms.mobile.server.NasUpdateCheck
import java.util.Locale

class ReleaseNotesTest {
    @Test fun apkNotesAreOptionalAndSurviveCacheRoundTripWithoutChangingArtifactIdentity() {
        val base = AndroidRelease("0.9.1", 901, "v2.0.1", 500, "a".repeat(64), "b".repeat(64), 26)
        assertNull(AndroidRelease.from(base.json())?.notes)
        val changed = base.json().put("summary_i18n", JSONObject().put("ru", "Описание APK"))
            .put("changelog", JSONArray(listOf("Fallback item", "x".repeat(401))))
        val parsed = requireNotNull(AndroidRelease.from(changed))
        assertEquals(base.download, parsed.download)
        assertEquals(base.sha256, parsed.sha256)
        assertEquals("Описание APK" to listOf("Fallback item"), parsed.notes?.forLocale(Locale.forLanguageTag("ru-RU")))
        assertEquals(parsed, AndroidRelease.from(JSONObject(parsed.json().toString())))
    }

    @Test fun nasNotesBelongToExactVersionAndCommitNotAnotherReleaseFromTheStatus() {
        val commit = "a".repeat(40)
        val body = JSONObject().put("status", "available")
            .put("installed_release", JSONObject().put("version", "2.0.1").put("summary", "Installed"))
            .put("trusted_apply_candidate", JSONObject().put("can_apply_from_ui", true)
                .put("latest", JSONObject().put("version", "2.0.2").put("commit", commit).put("summary", "Exact"))
                .put("available_release", JSONObject().put("version", "2.0.2").put("commit_sha", "b".repeat(40)).put("summary", "Wrong")))
        val result = NasUpdateCheck.from(body)
        assertEquals("Installed", result.installedNotes?.summary)
        assertEquals("Exact", result.candidateNotes?.summary)
        assertEquals(commit, result.candidate?.commit)
    }
}
