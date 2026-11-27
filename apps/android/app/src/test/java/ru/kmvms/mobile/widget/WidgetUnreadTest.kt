package ru.kmvms.mobile.widget

import org.json.JSONObject
import org.junit.Assert.*
import org.junit.Test
import java.util.UUID

class WidgetUnreadTest {
    @Test fun acceptsZeroAndActualLargeCountsWithoutInventingAnUnreadPushCounter() {
        for (count in listOf(0, 1, 999, 100000)) {
            val value = WidgetUnread(UUID.randomUUID().toString(), 19, count)
            assertEquals(value, WidgetUnread.parse(value.json().toString().toByteArray()))
        }
    }
    @Test fun rejectsInvalidNegativeOversizeAndNonBadgeMessages() {
        val valid = WidgetUnread(UUID.randomUUID().toString(), 2, 7).json()
        for (invalid in listOf(valid.toString().replace("unread_badge", "camera_event"),
            JSONObject(valid.toString()).put("count", -1).toString(),
            JSONObject(valid.toString()).put("count", 2147483648L).toString(),
            JSONObject(valid.toString()).put("epoch", "not-an-epoch").toString(),
            JSONObject(valid.toString()).put("revision", 0).toString(), "{}", "x".repeat(513))) {
            assertNull(WidgetUnread.parse(invalid.toByteArray()))
        }
    }

    @Test fun reusesOnlyTheSameEpochAndNeverRegressesAfterAQuietPush() {
        val first = WidgetUnread(UUID.randomUUID().toString(), 19, 2)
        val newer = first.copy(revision = 20, count = 3)
        assertEquals(EventPageBadge.UPDATE, pageBadgeUpdate(first, newer))
        assertEquals(EventPageBadge.CURRENT, pageBadgeUpdate(newer, first))
        assertEquals(EventPageBadge.CURRENT, pageBadgeUpdate(newer, newer))
        assertEquals(EventPageBadge.RESYNC, pageBadgeUpdate(newer, newer.copy(epoch = UUID.randomUUID().toString())))
        assertEquals(EventPageBadge.RESYNC, pageBadgeUpdate(newer, null))
        assertEquals(EventPageBadge.RESYNC, pageBadgeUpdate(null, newer))
    }

    @Test fun delayedConfigCannotRestoreAnOldDatabaseEpochOrRevision() {
        val old = WidgetUnread(UUID.randomUUID().toString(), 20, 2)
        val afterRestore = WidgetUnread(UUID.randomUUID().toString(), 1, 500)
        assertTrue(mayInstallBadge(null, old, null))
        assertTrue(mayInstallBadge(old, afterRestore, old.epoch))
        assertFalse(mayInstallBadge(afterRestore, old, old.epoch))
        assertFalse(mayInstallBadge(old.copy(revision = 21), old, old.epoch))
        assertFalse(mayInstallBadge(old, old, null))
    }
}
