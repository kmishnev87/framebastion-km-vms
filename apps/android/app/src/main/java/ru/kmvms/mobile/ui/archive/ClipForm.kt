package ru.kmvms.mobile.ui.archive

import android.app.DatePickerDialog
import android.text.format.Formatter
import androidx.compose.foundation.Canvas
import androidx.compose.foundation.layout.*
import androidx.compose.foundation.rememberScrollState
import androidx.compose.foundation.text.KeyboardOptions
import androidx.compose.foundation.verticalScroll
import androidx.compose.material.icons.Icons
import androidx.compose.material.icons.filled.ArrowDropDown
import androidx.compose.material3.*
import androidx.compose.runtime.*
import androidx.compose.runtime.saveable.rememberSaveable
import androidx.compose.ui.Modifier
import androidx.compose.ui.Alignment
import androidx.compose.ui.geometry.Offset
import androidx.compose.ui.geometry.Size
import androidx.compose.ui.platform.LocalContext
import androidx.compose.ui.platform.LocalConfiguration
import androidx.compose.ui.platform.testTag
import androidx.compose.ui.res.stringResource
import androidx.compose.ui.semantics.semantics
import androidx.compose.ui.semantics.testTagsAsResourceId
import androidx.compose.ui.text.input.KeyboardType
import androidx.compose.ui.text.style.TextOverflow
import androidx.compose.ui.state.ToggleableState
import androidx.compose.ui.unit.dp
import ru.kmvms.mobile.R
import ru.kmvms.mobile.archive.ArchiveCamera
import ru.kmvms.mobile.archive.ClipLimits
import ru.kmvms.mobile.archive.ClipPlan
import ru.kmvms.mobile.archive.ClipPackageItem
import ru.kmvms.mobile.archive.ClipPackagePlan
import ru.kmvms.mobile.archive.clipDuration
import ru.kmvms.mobile.archive.zoneLabel
import ru.kmvms.mobile.data.NasException
import kotlinx.coroutines.CancellationException
import kotlinx.coroutines.delay
import java.time.*
import java.time.format.DateTimeFormatter

data class ClipDraft(val cameraId: Long, val title: String, val start: OffsetDateTime, val end: OffsetDateTime)
data class ClipSelection(val cameraIds: List<Long>, val start: Long, val end: Long) {
    constructor(cameraId: Long?, start: Long, end: Long) : this(listOfNotNull(cameraId), start, end)
}

private const val MaxExportCameras = 16

@Composable fun ClipForm(cameras: List<ArchiveCamera>, zone: ZoneId, limits: ClipLimits?, busy: Boolean, initial: ClipDraft? = null,
                         preview: (suspend (Long, OffsetDateTime, OffsetDateTime) -> ClipPlan)? = null,
                         onRangeChange: ((ClipSelection?) -> Unit)? = null,
                         allowMultiple: Boolean = false,
                         previewPackage: (suspend (List<Long>, OffsetDateTime, OffsetDateTime) -> ClipPackagePlan)? = null,
                         create: (List<Long>,String,OffsetDateTime,OffsetDateTime) -> Unit) {
    var picked by rememberSaveable { mutableStateOf(initial?.cameraId?.takeIf { it > 0 }?.let { listOf(it) }.orEmpty()) }
    val multi = allowMultiple && limits?.packages == true
    val cameraIds = cameras.map(ArchiveCamera::id).distinct().filter(picked::contains).let { if (multi) it else it.take(1) }
    val packageDraft = cameraIds.size > 1
    var menu by remember { mutableStateOf(false) }
    var title by rememberSaveable { mutableStateOf(initial?.title.orEmpty()) }
    val initialStart = initial?.start?.atZoneSameInstant(zone)?.toLocalDateTime()
    val initialEnd = initial?.end?.atZoneSameInstant(zone)?.toLocalDateTime()
    var startText by rememberSaveable { mutableStateOf((initialStart ?: LocalDateTime.now(zone).minusMinutes(5).withSecond(0).withNano(0)).toString()) }
    var endText by rememberSaveable { mutableStateOf((initialEnd ?: LocalDateTime.now(zone).withSecond(0).withNano(0)).toString()) }
    var endExact by rememberSaveable { mutableStateOf<String?>(null) }
    val startLocal = LocalDateTime.parse(startText)
    val endLocal = endText.takeIf { it.isNotBlank() }?.let(LocalDateTime::parse)
    val start = if (initial != null && startLocal == initialStart) initial.start else clipInstant(startLocal, zone)
    val end = endExact?.let(OffsetDateTime::parse) ?: if (initial != null && endLocal == initialEnd) initial.end
        else endLocal?.let { clipInstant(it, zone) }
    val latest = if (limits != null) start?.plusSeconds(limits.seconds) else null
    val duration = if (start != null && end != null) Duration.between(start, end).toMillis() / 1000.0 else 0.0
    val validRange = start != null && end != null && latest != null && end.isAfter(start) && !end.isAfter(latest)
    val valid = cameraIds.size in 1..MaxExportCameras && validRange
    val background = limits?.background == true
    var rangeError by rememberSaveable { mutableIntStateOf(0) }
    val latestLabel = latest?.atZoneSameInstant(zone)?.format(DateTimeFormatter.ofPattern("dd.MM.yyyy HH:mm:ss"))
    fun applyEnd(value: OffsetDateTime, bound: OffsetDateTime) {
        val selected = if (value.isAfter(bound)) bound else value
        endText = selected.atZoneSameInstant(zone).toLocalDateTime().toString()
        endExact = selected.toString()
        rangeError = if (value.isAfter(bound)) R.string.clip_end_clamped else 0
    }
    var status by remember(cameraIds, start, end) { mutableIntStateOf(0) }
    var plan by remember(cameraIds, start, end) { mutableStateOf<ClipPlan?>(null) }
    var packagePlan by remember(cameraIds, start, end) { mutableStateOf<ClipPackagePlan?>(null) }
    val rangeListener by rememberUpdatedState(onRangeChange)
    DisposableEffect(cameraIds, start, end, validRange) {
        rangeListener?.invoke(if(validRange) ClipSelection(cameraIds,start!!.toInstant().toEpochMilli(),end!!.toInstant().toEpochMilli()) else null)
        onDispose { rangeListener?.invoke(null) }
    }
    LaunchedEffect(cameraIds, start, end, valid, background) {
        if (!valid || !background) return@LaunchedEffect
        delay(420)
        try {
            if (packageDraft) packagePlan = previewPackage?.invoke(cameraIds, start!!, end!!)
            else plan = preview?.invoke(cameraIds.single(), start!!, end!!)
        }
        catch (cancelled: CancellationException) { throw cancelled }
        catch (error: NasException) { status = if (error.httpStatus == 409) R.string.clip_source_unavailable else R.string.server_error }
        catch (_: Exception) { status = R.string.server_error }
    }
    val selectedPlan = packagePlan
    Column(Modifier.fillMaxSize()) {
      Column(Modifier.weight(1f).fillMaxWidth().verticalScroll(rememberScrollState()).padding(16.dp),verticalArrangement=Arrangement.spacedBy(14.dp)) {
        BoxWithConstraints(Modifier.fillMaxWidth()) {
            val menuWidth = maxWidth
            val screenHeight = LocalConfiguration.current.screenHeightDp
            val allSelected = cameras.isNotEmpty() && cameraIds.size == cameras.size
            val maySelectAll = cameras.size <= MaxExportCameras
            val caption = when {
                cameras.isEmpty() -> stringResource(R.string.clip_workspace_cameras_needed)
                multi && allSelected && cameras.size > 1 -> stringResource(R.string.clip_all_cameras)
                packageDraft -> stringResource(R.string.clip_selected_cameras, cameraIds.size)
                cameraIds.size == 1 -> cameras.first { it.id == cameraIds.single() }.name
                multi -> stringResource(R.string.clip_choose_cameras)
                else -> stringResource(R.string.choose_camera)
            }
            OutlinedButton(onClick={menu=true},enabled=!busy && cameras.isNotEmpty(),modifier=Modifier.fillMaxWidth().height(48.dp).testTag("clip-camera")) {
                Text(caption, modifier=Modifier.weight(1f), maxLines=1, overflow=TextOverflow.Ellipsis)
                Icon(Icons.Default.ArrowDropDown, contentDescription=null)
            }
            DropdownMenu(menu,{menu=false},modifier=Modifier.width(menuWidth)) {
                if (multi) {
                    DropdownMenuItem(text={Text(stringResource(R.string.clip_all_cameras),style=MaterialTheme.typography.titleSmall)},
                        onClick={picked=if(allSelected)emptyList() else cameras.map(ArchiveCamera::id).distinct()},
                        leadingIcon={TriStateCheckbox(when { allSelected -> ToggleableState.On; cameraIds.isNotEmpty() -> ToggleableState.Indeterminate; else -> ToggleableState.Off },null)},
                        enabled=maySelectAll,
                        modifier=Modifier.testTag("clip-camera-all"))
                    if (!maySelectAll) Text(stringResource(R.string.clip_package_camera_limit, MaxExportCameras),
                        style=MaterialTheme.typography.labelSmall,
                        modifier=Modifier.padding(start=16.dp,end=16.dp,bottom=8.dp).testTag("clip-camera-limit"))
                    HorizontalDivider()
                }
                val listLimit = (screenHeight * if (multi) .44f else .50f).dp.coerceIn(80.dp, 264.dp)
                Column(Modifier.fillMaxWidth().heightIn(max=listLimit).verticalScroll(rememberScrollState()).testTag("clip-camera-options")) {
                    cameras.forEach { camera ->
                        val checked = camera.id in cameraIds
                        DropdownMenuItem(text={Text(camera.name,maxLines=1,overflow=TextOverflow.Ellipsis)},
                            leadingIcon=if(multi) ({ Checkbox(checked, null) }) else null,
                            enabled=!multi || checked || cameraIds.size < MaxExportCameras,
                            onClick={ if (multi) picked = if(checked) cameraIds-camera.id else cameraIds+camera.id
                                else { picked=listOf(camera.id);menu=false } },modifier=Modifier.testTag("clip-camera-${camera.id}"))
                    }
                }
                if (multi) {
                    HorizontalDivider()
                    Row(Modifier.fillMaxWidth().padding(start=16.dp,end=8.dp),verticalAlignment=Alignment.CenterVertically) {
                        Text(stringResource(R.string.clip_selected_cameras,cameraIds.size),Modifier.weight(1f),
                            style=MaterialTheme.typography.labelMedium)
                        TextButton(onClick={menu=false},modifier=Modifier.testTag("clip-camera-done")) {
                            Text(stringResource(R.string.clip_camera_done))
                        }
                    }
                }
            }
        }
        OutlinedTextField(title,{title=it},label={Text(stringResource(R.string.clip_title))},singleLine=true,modifier=Modifier.fillMaxWidth().testTag("clip-title"))
        ClipMoment(R.string.from_time, startLocal, accept = { clipInstant(it, zone) != null }) {
            val next = clipInstant(it, zone)
            startText = it.toString()
            if (next != null && end != null && !end.isAfter(next)) {
                endText = ""; endExact = null; rangeError = R.string.clip_end_reset
            } else if (next != null && end != null && limits != null && end.isAfter(next.plusSeconds(limits.seconds))) {
                applyEnd(end, next.plusSeconds(limits.seconds))
            } else rangeError = 0
        }
        ClipMoment(R.string.to_time, endLocal ?: startLocal.plusMinutes(1), displayValue = endLocal != null,
            minDay = startLocal.toLocalDate(), maxDay = latest?.atZoneSameInstant(zone)?.toLocalDate(),
            timeHint = latestLabel?.let { stringResource(R.string.clip_end_latest, it) }, accept = {
                val candidate = clipInstant(it, zone)
                start != null && latest != null && candidate != null && candidate.isAfter(start)
            }) { local -> if (latest != null) clipInstant(local, zone)?.let { applyEnd(it, latest) } }
        if (latestLabel != null) Text(stringResource(if (rangeError == R.string.clip_end_clamped) R.string.clip_end_clamped
            else R.string.clip_end_latest, latestLabel), style=MaterialTheme.typography.labelMedium, modifier=Modifier.testTag("clip-end-bound"))
        else if(limits!=null)Text(stringResource(R.string.clip_limit,limits.seconds/3600,zoneLabel(zone)),style=MaterialTheme.typography.labelMedium)
        if(rangeError!=0 && rangeError!=R.string.clip_end_clamped)Text(stringResource(rangeError),color=MaterialTheme.colorScheme.error,
            style=MaterialTheme.typography.labelMedium, modifier=Modifier.testTag("clip-range-error"))
        if(background && packageDraft) {
            val items = selectedPlan?.items ?: cameras.filter { it.id in cameraIds }.map { ClipPackageItem(it.id,it.name,"checking",null,null,null) }
            val label = when {
                status != 0 -> status
                selectedPlan != null && selectedPlan.exportable == 0 -> if(items.any { it.status=="failed" }) R.string.clip_source_unavailable else R.string.clip_package_no_footage
                selectedPlan?.canStart == false -> R.string.clip_no_space
                selectedPlan?.spaceWarning == true -> R.string.clip_space_warning
                selectedPlan != null -> R.string.clip_package_skips
                valid -> R.string.clip_checking
                else -> R.string.clip_pick_range
            }
            val context = LocalContext.current
            Surface(color=MaterialTheme.colorScheme.surfaceVariant.copy(alpha=.45f),shape=MaterialTheme.shapes.medium) {
                Column(Modifier.fillMaxWidth().padding(12.dp),verticalArrangement=Arrangement.spacedBy(6.dp)) {
                    Row(Modifier.fillMaxWidth(),horizontalArrangement=Arrangement.spacedBy(10.dp)) {
                        Text(stringResource(R.string.clip_package_results,selectedPlan?.exportable ?: 0,cameraIds.size),Modifier.weight(1f),style=MaterialTheme.typography.labelLarge)
                        Text(stringResource(R.string.clip_size,selectedPlan?.bytes?.let { "≈ " + Formatter.formatShortFileSize(context,it) } ?: "—"),style=MaterialTheme.typography.labelMedium)
                    }
                    ClipPackageRows(items, preview=true)
                    Text(stringResource(label),style=MaterialTheme.typography.labelSmall)
                }
            }
        } else if(background) {
            val prepared = plan
            val label = when {
                status != 0 -> status
                prepared?.recorded == 0.0 -> R.string.clip_no_footage
                prepared?.canStart == false -> R.string.clip_no_space
                prepared?.spaceWarning == true -> R.string.clip_space_warning
                prepared?.coverageTruncated == true -> R.string.clip_coverage_partial
                prepared != null -> R.string.clip_has_gaps
                valid -> R.string.clip_checking
                else -> R.string.clip_pick_range
            }
            ClipPlanSummary(prepared, start, duration, label)
        }
      }
      Box(Modifier.fillMaxWidth().padding(horizontal=16.dp,vertical=10.dp)) {
        Button(onClick={create(cameraIds,title,start!!,end!!)},enabled=valid&&!busy&&(!background || if(packageDraft) (selectedPlan?.exportable ?: 0)>0 && selectedPlan?.canStart == true
            else (plan?.recorded ?: 0.0)>0 && plan?.canStart == true),modifier=Modifier.fillMaxWidth().height(48.dp).testTag("create-clip")) {
            Text(stringResource(R.string.create_clip))
        }
      }
    }
}

@Composable internal fun ClipPackageRows(items: List<ClipPackageItem>, preview: Boolean = false) {
    val context = LocalContext.current
    Column(Modifier.fillMaxWidth().heightIn(max=136.dp).verticalScroll(rememberScrollState())) {
        items.forEach { item ->
            val text = when(item.status) {
                "no_recordings" -> stringResource(R.string.clip_camera_no_recordings)
                "failed" -> stringResource(when(item.error) { "insufficient_export_space"->R.string.clip_no_space; "source_missing","invalid_source_recording"->R.string.clip_source_unavailable; else->R.string.clip_failed })
                "ready" -> clipDuration(item.seconds)
                "queued" -> if(preview) clipDuration(item.seconds) + (item.bytes?.let { "  ·  ≈ " + Formatter.formatShortFileSize(context,it) } ?: "") else stringResource(R.string.clip_queued)
                "running" -> stringResource(R.string.clip_running)
                else -> "—"
            }
            HorizontalDivider(color=MaterialTheme.colorScheme.outlineVariant)
            Row(Modifier.fillMaxWidth().padding(vertical=4.dp).testTag("clip-package-camera-${item.cameraId}"),verticalAlignment=Alignment.CenterVertically,
                horizontalArrangement=Arrangement.spacedBy(8.dp)) {
                Text(item.camera,Modifier.weight(1f),style=MaterialTheme.typography.labelMedium,maxLines=1,overflow=TextOverflow.Ellipsis)
                Text(text,Modifier.weight(1f,fill=false),style=MaterialTheme.typography.labelSmall,
                    color=if(item.status=="failed")MaterialTheme.colorScheme.error else MaterialTheme.colorScheme.onSurfaceVariant)
            }
        }
    }
}

internal fun clipInstant(value: LocalDateTime, zone: ZoneId): OffsetDateTime? =
    zone.rules.getValidOffsets(value).firstOrNull()?.let { value.atOffset(it) }

@Composable private fun ClipPlanSummary(plan: ClipPlan?, start: OffsetDateTime?, seconds: Double, label: Int) {
    val context = LocalContext.current
    val tinted = MaterialTheme.colorScheme.primary
    val base = MaterialTheme.colorScheme.surfaceVariant
    Surface(color = MaterialTheme.colorScheme.surfaceVariant.copy(alpha = .45f), shape = MaterialTheme.shapes.medium) {
        Column(Modifier.fillMaxWidth().padding(12.dp), verticalArrangement = Arrangement.spacedBy(5.dp)) {
            Row(Modifier.fillMaxWidth(),horizontalArrangement=Arrangement.spacedBy(12.dp)) {
                Text(stringResource(R.string.clip_selected_duration,clipDuration(seconds)), Modifier.weight(1f),style=MaterialTheme.typography.labelMedium)
                Text(stringResource(R.string.clip_expected_duration,clipDuration(plan?.recorded)), Modifier.weight(1f),style=MaterialTheme.typography.labelMedium)
            }
            Row(Modifier.fillMaxWidth(),horizontalArrangement=Arrangement.spacedBy(12.dp)) {
                Text(stringResource(R.string.clip_gap_duration,plan?.let { if(it.gaps<=0) "0:00" else clipDuration(it.gaps) } ?: "—"), Modifier.weight(1f),style=MaterialTheme.typography.labelMedium)
                Text(stringResource(R.string.clip_size,plan?.bytes?.let { "≈ " + Formatter.formatShortFileSize(context,it) } ?: "—"), Modifier.weight(1f),style=MaterialTheme.typography.labelMedium)
            }
            Canvas(Modifier.fillMaxWidth().height(6.dp)) {
                drawRect(base)
                if(start!=null && seconds>0) plan?.coverage?.forEach { episode ->
                    val left = (Duration.between(start.toInstant(),episode.start).toMillis()/1000.0/seconds).coerceIn(0.0,1.0)*size.width
                    val right = (Duration.between(start.toInstant(),episode.end).toMillis()/1000.0/seconds).coerceIn(0.0,1.0)*size.width
                    if(right>left) drawRect(tinted,Offset(left.toFloat(),0f),Size((right-left).toFloat(),size.height))
                }
            }
            Text(stringResource(label),style=MaterialTheme.typography.labelSmall)
        }
    }
}

@Composable private fun ClipMoment(label: Int, value: LocalDateTime, displayValue: Boolean = true, minDay: LocalDate? = null,
    maxDay: LocalDate? = null, timeHint: String? = null, accept: (LocalDateTime) -> Boolean, update: (LocalDateTime) -> Unit) {
    val context=LocalContext.current
    val prefix=if(label==R.string.from_time)"clip-start" else "clip-end"
    var editTime by remember { mutableStateOf(false) }
    var invalid by remember(value) { mutableStateOf(false) }
    Row(Modifier.fillMaxWidth(),horizontalArrangement=Arrangement.spacedBy(8.dp)) {
        OutlinedButton(onClick={
            val device = ZoneId.systemDefault()
            val day = value.toLocalDate().let { if (minDay != null && it < minDay) minDay else if (maxDay != null && it > maxDay) maxDay else it }
            DatePickerDialog(context,{_,year,month,date->
                val next = LocalDate.of(year,month+1,date).atTime(value.toLocalTime())
                invalid = !accept(next)
                if (!invalid) update(next)
            },day.year,day.monthValue-1,day.dayOfMonth).apply {
                minDay?.let { datePicker.minDate = it.atStartOfDay(device).toInstant().toEpochMilli() }
                maxDay?.let { datePicker.maxDate = it.atStartOfDay(device).toInstant().toEpochMilli() }
            }.show()
        },modifier=Modifier.weight(1.5f).testTag("$prefix-date")) {
            Text(stringResource(label)+"  "+if(displayValue)value.toLocalDate().format(DateTimeFormatter.ofPattern("dd.MM.yyyy")) else "—")
        }
        OutlinedButton(onClick={editTime=true},modifier=Modifier.weight(1f).testTag("$prefix-time")) {
            Text(if(displayValue)value.toLocalTime().format(DateTimeFormatter.ofPattern("HH:mm:ss")) else "—")
        }
    }
    if(invalid)Text(stringResource(R.string.clip_invalid_time),color=MaterialTheme.colorScheme.error,style=MaterialTheme.typography.labelSmall)
    if(editTime) ClipTimeDialog(prefix,value.toLocalTime(),{editTime=false}, { accept(value.toLocalDate().atTime(it)) }, hint=timeHint) { time ->
        update(value.toLocalDate().atTime(time));editTime=false;invalid=false
    }
}

/** Clips need second precision: a minute-only picker cannot select a short recording. */
@Composable internal fun ClipTimeDialog(prefix: String, initial: LocalTime, dismiss: () -> Unit,
    accept: (LocalTime) -> Boolean = { true }, hint: String? = null, choose: (LocalTime) -> Unit) {
    var hour by remember { mutableStateOf("%02d".format(initial.hour)) }
    var minute by remember { mutableStateOf("%02d".format(initial.minute)) }
    var second by remember { mutableStateOf("%02d".format(initial.second)) }
    val parsed=try { LocalTime.of(hour.toInt(),minute.toInt(),second.toInt()) } catch(_:Exception) { null }
    AlertDialog(onDismissRequest=dismiss,modifier=Modifier.semantics{testTagsAsResourceId=true},title={Text(stringResource(R.string.choose_time))},text={
        Column(verticalArrangement=Arrangement.spacedBy(8.dp)) {
          if(hint!=null) Text(hint,style=MaterialTheme.typography.labelMedium)
          Row(Modifier.fillMaxWidth(),horizontalArrangement=Arrangement.spacedBy(8.dp)) {
            listOf(Triple(R.string.hours,hour,{v:String->hour=v}),Triple(R.string.minutes,minute,{v:String->minute=v}),Triple(R.string.seconds,second,{v:String->second=v})).forEachIndexed { index,field ->
                OutlinedTextField(field.second,{new->if(new.length<=2&&new.all{it.isDigit()})field.third(new)},
                    label={Text(stringResource(field.first))},singleLine=true,
                    keyboardOptions=KeyboardOptions(keyboardType=KeyboardType.Number),
                    modifier=Modifier.weight(1f).testTag("$prefix-"+listOf("hour","minute","second")[index]))
            }
          }
        }
    },confirmButton={TextButton(onClick={parsed?.takeIf(accept)?.let(choose)},enabled=parsed!=null&&accept(parsed),modifier=Modifier.testTag("$prefix-time-confirm")){Text(stringResource(R.string.apply))}},
        dismissButton={TextButton(onClick=dismiss){Text(stringResource(R.string.cancel))}})
}
