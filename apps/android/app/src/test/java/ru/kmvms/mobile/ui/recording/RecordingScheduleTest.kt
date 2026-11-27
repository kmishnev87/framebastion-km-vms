package ru.kmvms.mobile.ui.recording

import org.json.JSONObject
import org.junit.Assert.*
import org.junit.Test

class RecordingScheduleTest {
    private val original = RecordingDraft("continuous", "camera", "none", "0", 1, null,
        allRecordingKinds, emptyList(), alertQuietMinutes = 4)

    @Test fun scheduledCameraUsesAlertOnlyProfileWithoutRepeatingRecordingSettings() {
        val draft = original.withMode("scheduled").copy(schedule = RecordingScheduleDraft(
            listOf(RecordingWindow(setOf(1, 5), 1320, 420)), followForAlerts = true))
        val body = draft.payload(7)
        val policy = body.getJSONObject("policy")
        assertTrue(draft.hasAlertInterval)
        assertFalse(body.has("schedule_capable"))
        assertEquals(4, body.getInt("alert_quiet_minutes"))
        assertEquals("camera", policy.getString("source"))
        assertEquals("none", policy.getString("profile"))
        assertEquals(0, policy.getInt("prebuffer_seconds"))
        assertEquals("schedule", policy.getJSONObject("schedule").getString("alerts"))
        val withoutAnalytics = draft.withSource("none")
        assertEquals("always", withoutAnalytics.payload(7).getJSONObject("policy").getJSONObject("schedule").getString("alerts"))
        assertFalse(withoutAnalytics.hasAlertInterval)
        val replacement = draft.withMode("continuous").payload(8, replacesSchedule = true)
        assertTrue(replacement.getBoolean("schedule_capable"))
        assertFalse(replacement.getJSONObject("policy").has("schedule"))
        assertFalse(original.payload(1).has("schedule_capable"))
    }

    @Test fun weeklyPreviewAndWireContractAgreeAcrossSundayAndMonday() {
        val value = RecordingScheduleDraft(listOf(
            RecordingWindow(setOf(7), 22*60, 7*60),
            RecordingWindow(setOf(1), 6*60, 9*60),
            RecordingWindow(setOf(3), 0, 0)), true)
        assertTrue(value.valid)
        assertEquals(listOf(0 to 540), value.bands(1))
        assertEquals(listOf(1320 to 1440), value.bands(7))
        assertEquals(listOf(0 to 1440), value.bands(3))
        assertEquals(value, RecordingScheduleDraft.from(JSONObject(value.json("ai").toString())))
        assertFalse(RecordingScheduleDraft(emptyList()).valid)
        assertFalse(RecordingWindow(setOf(1), 480, 480).valid)
    }
}
