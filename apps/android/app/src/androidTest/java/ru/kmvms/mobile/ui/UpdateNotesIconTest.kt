package ru.kmvms.mobile.ui

import androidx.compose.foundation.layout.Row
import androidx.compose.ui.test.*
import androidx.compose.ui.test.junit4.createComposeRule
import androidx.test.ext.junit.runners.AndroidJUnit4
import androidx.test.platform.app.InstrumentationRegistry
import org.junit.Rule
import org.junit.Test
import org.junit.runner.RunWith
import ru.kmvms.mobile.R
import ru.kmvms.mobile.update.ReleaseNotes

@RunWith(AndroidJUnit4::class)
class UpdateNotesIconTest {
    @get:Rule val compose = createComposeRule()

    @Test fun iconShowsOnlyTheSelectedComponentAndVersionNotes() {
        val context = InstrumentationRegistry.getInstrumentation().targetContext
        compose.setContent { KMVMSTheme { Row {
            UpdateNotesIcon("1.2.3", ReleaseNotes("NAS fixture change"), "nas-notes")
            UpdateNotesIcon("0.2.1", ReleaseNotes(changes = listOf("APK fixture change")), "apk-notes")
        } } }
        compose.onNodeWithText("NAS fixture change").assertDoesNotExist()
        compose.onNodeWithTag("apk-notes").performClick()
        compose.onNodeWithText(context.getString(R.string.update_notes_version, "0.2.1")).assertIsDisplayed()
        compose.onNodeWithText("APK fixture change").assertIsDisplayed()
        compose.onNodeWithText("NAS fixture change").assertDoesNotExist()
        compose.onNodeWithText(context.getString(R.string.close)).performClick()
        compose.onNodeWithTag("nas-notes").performClick()
        compose.onNodeWithText(context.getString(R.string.update_notes_version, "1.2.3")).assertIsDisplayed()
        compose.onNodeWithText("NAS fixture change").assertIsDisplayed()
        compose.onNodeWithText("APK fixture change").assertDoesNotExist()
    }
}
