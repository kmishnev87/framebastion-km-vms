package ru.kmvms.mobile.ui.events

import androidx.compose.ui.test.*
import androidx.compose.ui.test.junit4.createComposeRule
import androidx.test.ext.junit.runners.AndroidJUnit4
import org.junit.Assert.assertEquals
import org.junit.Rule
import org.junit.Test
import org.junit.runner.RunWith
import ru.kmvms.mobile.push.PushStatus
import ru.kmvms.mobile.ui.KMVMSTheme

@RunWith(AndroidJUnit4::class)
class PushDistributorFieldTest {
    @get:Rule val compose = createComposeRule()

    private fun state(alternatives: List<Pair<String, String>> = emptyList(), select: (String) -> Unit = {}) =
        PushRegistrationUi(null, true, false, PushStatus.READY, {}, {}, select, {}, distributors =
            PushDistributors("fixture.current", listOf("fixture.current" to "Current provider") + alternatives))

    @Test fun aSingleServiceIsVisibleWithoutAClickTarget() {
        compose.setContent { KMVMSTheme { PushDistributorField(state(), "service") } }
        compose.onNodeWithText("Current provider", substring = true).assertIsDisplayed()
        compose.onNodeWithTag("service").assertDoesNotExist()
    }

    @Test fun noRegistrationIsRequestedWhenTheDropdownOpensOrDismisses() {
        var selected = ""
        compose.setContent { KMVMSTheme { PushDistributorField(state(listOf("fixture.other" to "Other provider")) {
            selected = it
        }, "service") } }
        compose.onNodeWithTag("service").performClick()
        compose.onNodeWithText("Other provider").assertIsDisplayed()
        compose.runOnIdle { assertEquals("", selected) }
        androidx.test.platform.app.InstrumentationRegistry.getInstrumentation().uiAutomation
            .performGlobalAction(android.accessibilityservice.AccessibilityService.GLOBAL_ACTION_BACK)
        compose.waitUntil(5_000) { compose.onAllNodesWithText("Other provider").fetchSemanticsNodes().isEmpty() }
        compose.runOnIdle { assertEquals("", selected) }
        compose.onNodeWithTag("service").performClick()
        compose.onNodeWithText("Other provider").performClick()
        compose.runOnIdle { assertEquals("fixture.other", selected) }
    }
}
