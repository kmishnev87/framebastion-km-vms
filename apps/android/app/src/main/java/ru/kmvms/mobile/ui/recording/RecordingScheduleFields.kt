package ru.kmvms.mobile.ui.recording

import android.app.TimePickerDialog
import androidx.compose.foundation.Canvas
import androidx.compose.foundation.layout.*
import androidx.compose.foundation.selection.selectable
import androidx.compose.foundation.shape.RoundedCornerShape
import androidx.compose.material.icons.Icons
import androidx.compose.material.icons.filled.Close
import androidx.compose.material3.*
import androidx.compose.runtime.Composable
import androidx.compose.runtime.remember
import androidx.compose.ui.Alignment
import androidx.compose.ui.Modifier
import androidx.compose.ui.geometry.Offset
import androidx.compose.ui.geometry.Size
import androidx.compose.ui.platform.LocalConfiguration
import androidx.compose.ui.platform.LocalContext
import androidx.compose.ui.platform.testTag
import androidx.compose.ui.res.stringResource
import androidx.compose.ui.semantics.Role
import androidx.compose.ui.semantics.contentDescription
import androidx.compose.ui.semantics.selected
import androidx.compose.ui.semantics.semantics
import androidx.compose.ui.text.font.FontWeight
import androidx.compose.ui.unit.dp
import ru.kmvms.mobile.R
import ru.kmvms.mobile.ui.Accent
import ru.kmvms.mobile.ui.Muted
import ru.kmvms.mobile.ui.Outline
import java.time.DayOfWeek
import java.time.format.TextStyle
import java.util.Locale

private fun timeText(value: Int) = String.format(Locale.ROOT, "%02d:%02d", value / 60, value % 60)

@Composable
internal fun RecordingScheduleFields(schedule: RecordingScheduleDraft, showAlerts: Boolean, enabled: Boolean,
                                     change: (RecordingScheduleDraft) -> Unit) {
    val context = LocalContext.current
    val locale = LocalConfiguration.current.locales[0]
    val bands = remember(schedule.windows) { (1..7).map(schedule::bands) }
    fun replace(index: Int, window: RecordingWindow) =
        change(schedule.copy(windows = schedule.windows.mapIndexed { position, value -> if (position == index) window else value }))
    Text(stringResource(R.string.rec_schedule_title), fontWeight = FontWeight.SemiBold)
    Text(stringResource(R.string.rec_schedule_clock), style = MaterialTheme.typography.labelSmall, color = Muted)
    Column(Modifier.fillMaxWidth().testTag("recording-schedule-week"), verticalArrangement = Arrangement.spacedBy(4.dp)) {
        Row(Modifier.fillMaxWidth().padding(start = 34.dp), horizontalArrangement = Arrangement.SpaceBetween) {
            listOf("00", "06", "12", "18", "24").forEach { Text(it, style = MaterialTheme.typography.labelSmall, color = Muted) }
        }
        bands.forEachIndexed { index, values ->
            val day = DayOfWeek.of(index + 1)
            val description = day.getDisplayName(TextStyle.FULL, locale) + ": " +
                (values.joinToString(", ") { (start, end) -> "${timeText(start)}–${timeText(end)}" }
                    .ifEmpty { stringResource(R.string.rec_schedule_no_recording) })
            Row(verticalAlignment = Alignment.CenterVertically) {
                Text(day.getDisplayName(TextStyle.SHORT, locale), Modifier.width(34.dp),
                    style = MaterialTheme.typography.labelSmall, color = Muted, maxLines = 1)
                Canvas(Modifier.weight(1f).height(10.dp).semantics { contentDescription = description }) {
                    drawRect(Outline.copy(alpha = .5f))
                    values.forEach { (from, to) ->
                        drawRect(Accent, Offset(size.width * from / 1440f, 0f), Size(size.width * (to-from) / 1440f, size.height))
                    }
                }
            }
        }
    }
    schedule.windows.forEachIndexed { index, item ->
        Column(verticalArrangement = Arrangement.spacedBy(4.dp), modifier = Modifier.testTag("recording-window-$index")) {
            Row(verticalAlignment = Alignment.CenterVertically) {
                Text(stringResource(R.string.rec_schedule_interval, index + 1), Modifier.weight(1f), style = MaterialTheme.typography.labelLarge)
                IconButton(enabled = enabled, onClick = {
                    change(schedule.copy(windows = schedule.windows.filterIndexed { position, _ -> position != index }))
                }) { Icon(Icons.Default.Close, stringResource(R.string.rec_schedule_remove, index + 1)) }
            }
            Row(Modifier.fillMaxWidth(), horizontalArrangement = Arrangement.spacedBy(3.dp)) {
                (1..7).forEach { day ->
                    val selectedDay = day in item.days
                    val dayName = DayOfWeek.of(day)
                    Surface(onClick = {
                        replace(index, item.copy(days = if (selectedDay) item.days - day else item.days + day))
                    }, enabled = enabled, modifier = Modifier.weight(1f).heightIn(min = 40.dp).semantics {
                        selected = selectedDay
                        contentDescription = dayName.getDisplayName(TextStyle.FULL, locale)
                    }, shape = RoundedCornerShape(5.dp),
                        color = if (selectedDay) Accent.copy(alpha = .13f) else MaterialTheme.colorScheme.surfaceVariant) {
                        Box(contentAlignment = Alignment.Center) {
                            Text(dayName.getDisplayName(TextStyle.NARROW, locale), style = MaterialTheme.typography.labelLarge)
                        }
                    }
                }
            }
            Row(Modifier.fillMaxWidth(), horizontalArrangement = Arrangement.spacedBy(6.dp), verticalAlignment = Alignment.CenterVertically) {
                listOf(true, false).forEach { start ->
                    val value = if (start) item.start else item.end
                    OutlinedButton(onClick = {
                        TimePickerDialog(context, { _, hour, minute ->
                            if (start) replace(index, item.copy(start = hour * 60 + minute))
                            else replace(index, item.copy(end = hour * 60 + minute))
                        }, value / 60, value % 60, true).show()
                    }, enabled = enabled && !item.allDay, modifier = Modifier.weight(1f).testTag("recording-window-$index-${if(start) "start" else "end"}"),
                        contentPadding = PaddingValues(horizontal = 4.dp)) {
                        Text(stringResource(if (start) R.string.rec_schedule_start else R.string.rec_schedule_end) + " " + timeText(value))
                    }
                }
            }
            Row(verticalAlignment = Alignment.CenterVertically) {
                Checkbox(item.allDay, { next ->
                    replace(index, if (next) item.copy(start = 0, end = 0) else item.copy(start = 480, end = 1080))
                }, enabled = enabled)
                Text(stringResource(R.string.rec_schedule_all_day), style = MaterialTheme.typography.bodySmall)
                if (item.end < item.start) Text(stringResource(R.string.rec_schedule_next_day),
                    Modifier.padding(start = 8.dp), style = MaterialTheme.typography.labelSmall, color = Muted)
            }
            if (!item.valid) Text(stringResource(R.string.rec_schedule_invalid), color = MaterialTheme.colorScheme.error,
                style = MaterialTheme.typography.labelSmall)
        }
    }
    if (schedule.windows.isEmpty()) Text(stringResource(R.string.rec_schedule_empty), color = Muted, style = MaterialTheme.typography.bodySmall)
    OutlinedButton(onClick = { change(schedule.copy(windows = schedule.windows + RecordingWindow())) },
        enabled = enabled && schedule.windows.size < 14, modifier = Modifier.testTag("recording-add-window")) {
        Text("+ " + stringResource(R.string.rec_schedule_add))
    }
    if (showAlerts) {
        Text(stringResource(R.string.rec_schedule_alerts), fontWeight = FontWeight.SemiBold)
        listOf(false, true).forEach { follow ->
            val checked = schedule.followForAlerts == follow
            Row(Modifier.fillMaxWidth().heightIn(min = 44.dp).selectable(checked, enabled = enabled,
                role = Role.RadioButton, onClick = { change(schedule.copy(followForAlerts = follow)) }),
                verticalAlignment = Alignment.CenterVertically) {
                RadioButton(checked, onClick = null, enabled = enabled, modifier = Modifier.padding(horizontal = 8.dp))
                Text(stringResource(if(follow) R.string.rec_schedule_alerts_schedule else R.string.rec_schedule_alerts_always))
            }
        }
    }
}
