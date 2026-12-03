package ru.kmvms.mobile.ui

import android.graphics.Bitmap
import androidx.compose.material3.Text
import androidx.compose.runtime.*
import androidx.compose.ui.Modifier
import androidx.compose.ui.platform.testTag
import androidx.compose.ui.test.*
import androidx.compose.ui.test.junit4.createComposeRule
import androidx.test.platform.app.InstrumentationRegistry
import org.junit.Rule
import org.junit.Test
import java.io.File
import java.time.LocalDate
import java.time.LocalDateTime
import org.junit.Assert.assertEquals

class ProductDateTimeDialogTest {
    @get:Rule val compose = createComposeRule()
    private val initial = LocalDateTime.of(2026, 12, 3, 19, 5, 12)

    @Test fun dateOnlyShowsNoClockAndHonorsDayBounds() {
        var result: LocalDateTime? = null
        compose.setContent {
            KMVMSTheme {
                var open by remember { mutableStateOf(true) }
                Text("Calendar test")
                if (open) ProductDateTimeDialog(DateTimePickerMode.Date, initial, "date", { open = false },
                    minDay = LocalDate.of(2026, 12, 2), maxDay = LocalDate.of(2026, 12, 4)) {
                    result = it; open = false
                }
            }
        }
        compose.onNodeWithTag("date-hour").assertDoesNotExist()
        compose.onNodeWithTag("date-day-2026-12-01").assertIsNotEnabled()
        compose.onNodeWithTag("date-day-2026-12-04").performScrollTo().performClick()
        compose.onNodeWithTag("date-time-confirm").performClick()
        compose.runOnIdle { assertEquals(initial.plusDays(1), result) }
    }

    @Test fun dateAndSecondsAreAppliedTogether() {
        var result: LocalDateTime? = null
        compose.setContent {
            KMVMSTheme {
                var open by remember { mutableStateOf(true) }
                Text("Calendar test", Modifier.testTag("calendar-underlay"))
                if (open) ProductDateTimeDialog(DateTimePickerMode.DateTime, initial, "moment", { open = false }) {
                    result = it; open = false
                }
            }
        }
        compose.onNodeWithTag("moment-day-2026-12-04").performScrollTo().performClick()
        compose.waitForIdle()
        val instr = InstrumentationRegistry.getInstrumentation()
        if (InstrumentationRegistry.getArguments().getString("captureCalendarFixture") == "true") {
            val bitmap = instr.uiAutomation.takeScreenshot()
            File(instr.targetContext.getExternalFilesDir(null), "android-calendar-datetime.png").outputStream().use {
                bitmap.compress(Bitmap.CompressFormat.PNG, 100, it)
            }
            bitmap.recycle()
        }
        compose.onNodeWithTag("moment-hour").performScrollTo().performTextReplacement("08")
        compose.onNodeWithTag("moment-second").performScrollTo().performTextReplacement("59")
        compose.onNodeWithTag("moment-time-confirm").performClick()
        compose.runOnIdle { assertEquals(initial.plusDays(1).withHour(8).withSecond(59), result) }
    }

    @Test fun recurringTimeHasNeitherCalendarNorSeconds() {
        var result: LocalDateTime? = null
        compose.setContent {
            KMVMSTheme {
                var open by remember { mutableStateOf(true) }
                if (open) ProductDateTimeDialog(DateTimePickerMode.Time, initial, "schedule", { open = false }) {
                    result = it; open = false
                }
            }
        }
        compose.onNodeWithTag("schedule-day-2026-12-03").assertDoesNotExist()
        compose.onNodeWithTag("schedule-second").assertDoesNotExist()
        compose.onNodeWithTag("schedule-hour").performTextReplacement("24")
        compose.onNodeWithTag("schedule-time-confirm").assertIsNotEnabled()
        compose.onNodeWithTag("schedule-hour").performTextReplacement("00")
        compose.onNodeWithTag("schedule-minute").performTextReplacement("07")
        compose.onNodeWithTag("schedule-time-confirm").performClick()
        compose.runOnIdle { assertEquals(initial.withHour(0).withMinute(7).withSecond(0), result) }
    }
}
