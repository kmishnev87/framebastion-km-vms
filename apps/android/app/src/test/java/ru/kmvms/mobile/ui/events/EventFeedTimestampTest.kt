package ru.kmvms.mobile.ui.events

import org.junit.Assert.assertEquals
import org.junit.Test
import java.time.Instant
import java.time.ZoneId

class EventFeedTimestampTest {
    private val zone = ZoneId.of("Asia/Yekaterinburg")
    private val separator = "\u00a0\u00a0—\u00a0\u00a0"

    @Test fun timePrecedesDateWithoutSecondsOrComma() {
        assertEquals("22:42${separator}21.11.2026", formatEventFeedTimestamp(Instant.parse("2026-11-21T17:42:55Z"), zone))
    }

    @Test fun midnightUsesTheNasCalendar() {
        assertEquals("00:02${separator}21.11.2026", formatEventFeedTimestamp(Instant.parse("2026-11-20T19:02:55Z"), zone))
    }
}
