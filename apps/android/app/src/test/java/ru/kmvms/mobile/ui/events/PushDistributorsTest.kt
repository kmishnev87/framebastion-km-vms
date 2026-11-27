package ru.kmvms.mobile.ui.events

import org.junit.Assert.*
import org.junit.Test

class PushDistributorsTest {
    @Test fun activeOnlyChoiceRemainsReadOnly() {
        val sole = PushDistributors("known", listOf("known" to "Working provider"))
        assertFalse(sole.canChoose)
        assertFalse(sole.selectable("known"))
        assertFalse(PushDistributors().canChoose)
    }

    @Test fun onlyAnotherInstalledCompatibleServiceCanBeSelected() {
        val two = PushDistributors("known", listOf("known" to "Working provider", "other" to "Alternative"))
        assertTrue(two.canChoose)
        assertTrue(two.selectable("other"))
        assertFalse(two.selectable("known"))
        assertFalse(two.selectable("unknown"))
    }
}
