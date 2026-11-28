package ru.kmvms.mobile.ui

import androidx.compose.runtime.saveable.listSaver
import ru.kmvms.mobile.events.MobileVideoRequest

internal val MobileVideoRequest.destination: Section
    get() = if (archiveTime == null) Section.LIVE else Section.CHRONOLOGY

internal fun MobileVideoRequest.forSection(section: Section): MobileVideoRequest? =
    takeIf { destination == section }

internal fun videoScreenStateKey(profileId: String?, section: Section, request: MobileVideoRequest? = null): String {
    val base = "${profileId ?: "connection"}:${section.name}"
    return request?.forSection(section)?.let { "$base:handoff:${it.key}" } ?: base
}

/** Preserve the launch mode through Activity recreation, not through leaving Live. */
internal val videoRequestSaver = listSaver<MobileVideoRequest?, Any>(
    save = { request -> request?.let { listOf(it.cameraId, it.cameraName, it.archiveTime ?: -1L, it.key,
        it.singleCamera, it.returnToEvents, it.archivePlaybackRef.orEmpty()) } ?: emptyList() },
    restore = { values -> if (values.isEmpty()) null else MobileVideoRequest(
        values[0] as Long, values[1] as String, (values[2] as Long).takeIf { it >= 0 }, values[3] as String, values[4] as Boolean,
        values.getOrNull(5) as? Boolean ?: false, (values.getOrNull(6) as? String)?.takeIf(String::isNotEmpty)) }
)
