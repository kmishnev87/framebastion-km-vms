package ru.kmvms.mobile.ui.chronology

import org.junit.Assert.assertEquals
import org.junit.Assert.assertTrue
import org.junit.Test
import ru.kmvms.mobile.core.TimelineViewport

class TimelineStaticGeometryTest {
    @Test fun shortSegmentsClipAtBoundariesAndStillSeekWithinTheRealRecording() {
        val viewport = TimelineViewport(0, 86_400_000, 10_000, 10_000)
        val first = listOf(1000L to 10_000L, 9000L to 12_000L, 15_000L to 15_001L, 20_000L to 21_000L)
        val second = listOf(18_000L to 22_000L)
        val spans = projectedTimelineSpans(viewport, 100f, listOf(first, second))
        assertEquals(listOf(LaneSpan(0f, 20f, 0), LaneSpan(50f, 2f, 0), LaneSpan(80f, 20f, 1)), spans)
        assertEquals(15_000L, viewport.hit(0.51f, 100f, first))
        assertTrue(projectedTimelineSpans(viewport.shifted(900_000), 100f, listOf(first, second)).isEmpty())
    }
}
