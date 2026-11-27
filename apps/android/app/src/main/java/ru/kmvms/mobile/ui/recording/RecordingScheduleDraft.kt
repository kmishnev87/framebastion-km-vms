package ru.kmvms.mobile.ui.recording

import org.json.JSONArray
import org.json.JSONObject

internal fun regularRecording(mode: String) = mode == "continuous" || mode == "scheduled"

internal data class RecordingWindow(
    val days: Set<Int> = (1..5).toSet(), val start: Int = 480, val end: Int = 1080,
) {
    val allDay get() = start == 0 && end == 0
    val valid get() = days.isNotEmpty() && days.all { it in 1..7 } &&
        start in 0..1439 && end in 0..1439 && (start != end || allDay)
    fun json() = JSONObject().put("days", JSONArray(days.sorted())).put("start", start).put("end", end)
}

internal data class RecordingScheduleDraft(
    val windows: List<RecordingWindow> = emptyList(), val followForAlerts: Boolean = false,
) {
    val valid get() = windows.size in 1..14 && windows.all(RecordingWindow::valid)
    fun json(source: String) = JSONObject()
        .put("windows", JSONArray(windows.map(RecordingWindow::json)))
        .put("alerts", if (source != "none" && followForAlerts) "schedule" else "always")

    fun bands(day: Int): List<Pair<Int, Int>> {
        val previous = (day + 5) % 7 + 1
        val pieces = windows.filter(RecordingWindow::valid).flatMap { item ->
            when {
                item.allDay -> listOfNotNull((0 to 1440).takeIf { day in item.days })
                item.start < item.end -> listOfNotNull((item.start to item.end).takeIf { day in item.days })
                else -> listOfNotNull((item.start to 1440).takeIf { day in item.days },
                    (0 to item.end).takeIf { item.end > 0 && previous in item.days })
            }
        }.sortedBy { it.first }
        val merged = mutableListOf<Pair<Int, Int>>()
        pieces.forEach { part ->
            val last = merged.lastOrNull()
            if (last != null && part.first <= last.second)
                merged[merged.lastIndex] = last.first to maxOf(last.second, part.second)
            else merged += part
        }
        return merged
    }

    companion object {
        fun from(value: JSONObject): RecordingScheduleDraft {
            val items = value.optJSONArray("windows") ?: return RecordingScheduleDraft()
            val windows = (0 until minOf(items.length(), 14)).mapNotNull { index ->
                val item = items.optJSONObject(index) ?: return@mapNotNull null
                val days = item.optJSONArray("days") ?: return@mapNotNull null
                RecordingWindow((0 until minOf(days.length(), 7)).map { days.optInt(it) }.toSet(),
                    item.optInt("start", -1), item.optInt("end", -1)).takeIf(RecordingWindow::valid)
            }
            return RecordingScheduleDraft(windows, value.optString("alerts") == "schedule")
        }
    }
}
