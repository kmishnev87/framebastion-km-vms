package ru.kmvms.mobile.ui

import androidx.compose.foundation.layout.*
import androidx.compose.foundation.rememberScrollState
import androidx.compose.foundation.text.KeyboardOptions
import androidx.compose.foundation.verticalScroll
import androidx.compose.material3.*
import androidx.compose.runtime.*
import androidx.compose.runtime.saveable.rememberSaveable
import androidx.compose.ui.Alignment
import androidx.compose.ui.Modifier
import androidx.compose.ui.platform.LocalConfiguration
import androidx.compose.ui.platform.testTag
import androidx.compose.ui.res.stringResource
import androidx.compose.ui.semantics.contentDescription
import androidx.compose.ui.semantics.selected
import androidx.compose.ui.semantics.semantics
import androidx.compose.ui.semantics.testTagsAsResourceId
import androidx.compose.ui.text.input.KeyboardType
import androidx.compose.ui.text.style.TextAlign
import androidx.compose.ui.unit.dp
import ru.kmvms.mobile.R
import java.time.*
import java.time.format.DateTimeFormatter
import java.time.format.FormatStyle
import java.time.format.TextStyle
import java.util.Locale

internal enum class DateTimePickerMode { Date, DateTime, Time }

internal fun productClockTime(hour: String, minute: String, second: String): LocalTime? =
    runCatching { LocalTime.of(hour.toInt(), minute.toInt(), second.toInt()) }.getOrNull()

internal fun productCalendarCells(month: YearMonth): List<LocalDate?> {
    val offset = month.atDay(1).dayOfWeek.value - 1
    return List(42) { i -> (i - offset + 1).takeIf { it in 1..month.lengthOfMonth() }?.let(month::atDay) }
}

private fun Int.paddedClock() = toString().padStart(2, '0')

@Composable
internal fun ProductTimeSelection(value: Int, prefix: String, change: (Int) -> Unit, trigger: @Composable (() -> Unit) -> Unit) {
    var open by rememberSaveable { mutableStateOf(false) }
    trigger { open = true }
    if (open) ProductDateTimeDialog(DateTimePickerMode.Time, LocalDate.of(2000, 1, 3).atTime(value / 60, value % 60),
        prefix, dismiss = { open = false }) {
        change(it.hour * 60 + it.minute); open = false
    }
}

@Composable
internal fun ProductDateTimeDialog(
    mode: DateTimePickerMode, initial: LocalDateTime, prefix: String, dismiss: () -> Unit,
    seconds: Boolean = mode == DateTimePickerMode.DateTime, minDay: LocalDate? = null, maxDay: LocalDate? = null,
    hint: String? = null, clear: (() -> Unit)? = null, accept: (LocalDateTime) -> Boolean = { true },
    apply: (LocalDateTime) -> Unit,
) {
    val locale = LocalConfiguration.current.locales[0] ?: Locale.getDefault()
    val firstDay = initial.toLocalDate().let {
        when { minDay != null && it < minDay -> minDay; maxDay != null && it > maxDay -> maxDay; else -> it }
    }
    var selectedValue by rememberSaveable { mutableStateOf(firstDay.toString()) }
    var shownMonth by rememberSaveable { mutableStateOf(YearMonth.from(firstDay).toString()) }
    var hour by rememberSaveable { mutableStateOf(initial.hour.paddedClock()) }
    var minute by rememberSaveable { mutableStateOf(initial.minute.paddedClock()) }
    var second by rememberSaveable { mutableStateOf(initial.second.paddedClock()) }
    val selectedDay = LocalDate.parse(selectedValue)
    val month = YearMonth.parse(shownMonth)
    val clock = if (mode == DateTimePickerMode.Date) initial.toLocalTime() else productClockTime(hour, minute, if (seconds) second else "00")
    val moment = clock?.let(selectedDay::atTime)
    fun dayAllowed(day: LocalDate) = (minDay == null || day >= minDay) && (maxDay == null || day <= maxDay)
    fun monthAllowed(value: YearMonth) = value.year in 1..9999 &&
        (minDay == null || value.atEndOfMonth() >= minDay) && (maxDay == null || value.atDay(1) <= maxDay)

    AlertDialog(
        onDismissRequest = dismiss,
        modifier = Modifier.testTag(prefix + "-picker").semantics { testTagsAsResourceId = true },
        title = { Text(stringResource(when (mode) {
            DateTimePickerMode.Date -> R.string.picker_choose_date
            DateTimePickerMode.DateTime -> R.string.picker_choose_date_time
            DateTimePickerMode.Time -> R.string.choose_time
        }), style = MaterialTheme.typography.titleMedium) },
        text = {
            Column(Modifier.fillMaxWidth().verticalScroll(rememberScrollState()), verticalArrangement = Arrangement.spacedBy(6.dp)) {
                if (mode != DateTimePickerMode.Time) {
                    val previous = month.minusMonths(1)
                    val next = month.plusMonths(1)
                    Row(Modifier.fillMaxWidth(), verticalAlignment = Alignment.CenterVertically) {
                        CalendarMonthButton("‹", stringResource(R.string.picker_previous_month), monthAllowed(previous)) { shownMonth = previous.toString() }
                        Text(month.format(DateTimeFormatter.ofPattern("LLLL yyyy", locale)),
                            modifier = Modifier.weight(1f), textAlign = TextAlign.Center, style = MaterialTheme.typography.bodyMedium)
                        CalendarMonthButton("›", stringResource(R.string.picker_next_month), monthAllowed(next)) { shownMonth = next.toString() }
                    }
                    Row(Modifier.fillMaxWidth()) {
                        DayOfWeek.entries.forEach { day ->
                            Box(Modifier.weight(1f).height(18.dp), contentAlignment = Alignment.Center) {
                                Text(day.getDisplayName(TextStyle.NARROW, locale), color = MaterialTheme.colorScheme.onSurfaceVariant,
                                    style = MaterialTheme.typography.labelSmall)
                            }
                        }
                    }
                    productCalendarCells(month).chunked(7).forEach { week ->
                        Row(Modifier.fillMaxWidth(), horizontalArrangement = Arrangement.spacedBy(2.dp)) {
                            week.forEach { day ->
                                if (day == null) Spacer(Modifier.weight(1f).height(38.dp))
                                else {
                                    val active = day == selectedDay
                                    val name = day.format(DateTimeFormatter.ofLocalizedDate(FormatStyle.FULL).withLocale(locale))
                                    TextButton(
                                        onClick = { selectedValue = day.toString() }, enabled = dayAllowed(day),
                                        modifier = Modifier.weight(1f).height(38.dp).testTag(prefix + "-day-" + day).semantics {
                                            selected = active; contentDescription = name
                                        }, contentPadding = PaddingValues(0.dp), shape = MaterialTheme.shapes.extraSmall,
                                        colors = ButtonDefaults.textButtonColors(
                                            containerColor = if (active) MaterialTheme.colorScheme.primaryContainer else MaterialTheme.colorScheme.surface,
                                            contentColor = if (active) MaterialTheme.colorScheme.onPrimaryContainer else MaterialTheme.colorScheme.onSurface,
                                        ),
                                    ) { Text(day.dayOfMonth.toString(), style = MaterialTheme.typography.bodySmall) }
                                }
                            }
                        }
                    }
                }
                if (mode != DateTimePickerMode.Date) {
                    if (hint != null) Text(hint, style = MaterialTheme.typography.labelMedium)
                    Row(Modifier.fillMaxWidth(), horizontalArrangement = Arrangement.spacedBy(6.dp)) {
                        PickerClockField(hour, { hour = it }, R.string.hours, prefix + "-hour", Modifier.weight(1f))
                        PickerClockField(minute, { minute = it }, R.string.minutes, prefix + "-minute", Modifier.weight(1f))
                        if (seconds) PickerClockField(second, { second = it }, R.string.seconds, prefix + "-second", Modifier.weight(1f))
                    }
                }
            }
        },
        confirmButton = {
            TextButton(onClick = { moment?.takeIf(accept)?.let(apply) },
                enabled = moment != null && dayAllowed(selectedDay) && accept(moment),
                modifier = Modifier.testTag(prefix + "-time-confirm")) { Text(stringResource(R.string.apply)) }
        },
        dismissButton = {
            Row {
                if (clear != null) TextButton(onClick = clear) { Text(stringResource(R.string.all_dates)) }
                TextButton(onClick = dismiss) { Text(stringResource(R.string.cancel)) }
            }
        },
    )
}

@Composable private fun CalendarMonthButton(icon: String, label: String, enabled: Boolean, click: () -> Unit) {
    TextButton(onClick = click, enabled = enabled, modifier = Modifier.size(42.dp)
        .semantics { contentDescription = label }, contentPadding = PaddingValues(0.dp)) {
        Text(icon, style = MaterialTheme.typography.titleLarge)
    }
}

@Composable private fun PickerClockField(value: String, update: (String) -> Unit, label: Int, tag: String, modifier: Modifier) {
    OutlinedTextField(value, { if (it.length <= 2 && it.all { c -> c in '0'..'9' }) update(it) },
        modifier = modifier.testTag(tag), label = { Text(stringResource(label), maxLines = 1) },
        keyboardOptions = KeyboardOptions(keyboardType = KeyboardType.Number), singleLine = true)
}
