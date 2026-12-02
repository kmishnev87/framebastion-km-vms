package ru.kmvms.mobile.ui.chronology

import androidx.compose.foundation.Canvas
import androidx.compose.foundation.gestures.detectDragGestures
import androidx.compose.foundation.gestures.detectTapGestures
import androidx.compose.foundation.layout.*
import androidx.compose.material3.*
import androidx.compose.runtime.*
import androidx.compose.runtime.saveable.rememberSaveable
import androidx.compose.ui.Alignment
import androidx.compose.ui.Modifier
import androidx.compose.ui.draw.drawWithCache
import androidx.compose.ui.geometry.Offset
import androidx.compose.ui.geometry.Size
import androidx.compose.ui.graphics.Color
import androidx.compose.ui.graphics.graphicsLayer
import androidx.compose.ui.graphics.drawscope.drawIntoCanvas
import androidx.compose.ui.graphics.drawscope.Stroke
import androidx.compose.ui.graphics.nativeCanvas
import androidx.compose.ui.input.pointer.pointerInput
import androidx.compose.ui.platform.LocalDensity
import androidx.compose.ui.platform.testTag
import androidx.compose.ui.res.stringResource
import androidx.compose.ui.semantics.contentDescription
import androidx.compose.ui.semantics.semantics
import androidx.compose.ui.text.style.TextOverflow
import androidx.compose.ui.text.style.TextAlign
import androidx.compose.ui.unit.dp
import ru.kmvms.mobile.R
import ru.kmvms.mobile.chronology.ChronologyState
import ru.kmvms.mobile.chronology.TimelineRange
import ru.kmvms.mobile.core.TimelineViewport
import ru.kmvms.mobile.data.Camera
import ru.kmvms.mobile.ui.Accent
import ru.kmvms.mobile.ui.Muted
import ru.kmvms.mobile.ui.Outline
import ru.kmvms.mobile.ui.archive.ClipSelection
import java.time.Instant
import java.time.ZoneId
import java.time.format.DateTimeFormatter

private val CursorTimeFormat = DateTimeFormatter.ofPattern("dd.MM HH:mm:ss")
private val TickDateFormat = DateTimeFormatter.ofPattern("dd.MM")
private val TickTimeFormat = DateTimeFormatter.ofPattern("HH:mm")

internal data class LaneSpan(val left: Float, val width: Float, val row: Int)
internal data class ClipRulerPreview(val selection: ClipSelection, val viewport: TimelineViewport,
                                    val cameras: List<Long>, val ranges: Map<Long, List<TimelineRange>>)

internal fun clipRulerViewport(selection: ClipSelection, zone: ZoneId): TimelineViewport {
    val day = Instant.ofEpochMilli(selection.start).atZone(zone).toLocalDate()
    val range = selection.end - selection.start
    val span = listOf(5,15,60,180,360,720,1440,4320).map { it * 60_000L }
        .first { it >= range + range / 5 }
    return TimelineViewport.around(day.atStartOfDay(zone).toInstant().toEpochMilli(),
        day.plusDays(1).atStartOfDay(zone).toInstant().toEpochMilli(), selection.start + range / 2, span)
}

internal fun projectedTimelineSpans(viewport: TimelineViewport, width: Float, lanes: List<List<Pair<Long, Long>>>) =
    lanes.flatMapIndexed { row, intervals ->
        intervals.mapNotNull { (start, end) ->
            if (end <= viewport.start || start >= viewport.end) null
            else {
                val left = viewport.fraction(start).coerceIn(0f, 1f) * width
                val right = viewport.fraction(end).coerceIn(0f, 1f) * width
                LaneSpan(left, (right - left).coerceAtLeast(2f), row)
            }
        }
    }

@Composable internal fun TimelineRuler(state: ChronologyState, cameras: List<Camera>, seek: (Long) -> Unit,
                                      visibleWindow:(Long,Long)->Unit, fullscreen: Boolean = false,
                                      onScrubbing: (Boolean) -> Unit = {},
                                      fullscreenControls: (@Composable () -> Unit)? = null,
                                      clipPreview: ClipRulerPreview? = null, readOnly: Boolean = false) {
    val (dayStart, dayEnd) = remember(state.day, state.zone) {
        state.day.atStartOfDay(state.zone).toInstant().toEpochMilli() to
            state.day.plusDays(1).atStartOfDay(state.zone).toInstant().toEpochMilli()
    }
    var scale by rememberSaveable { mutableIntStateOf(if (fullscreen) TimelineViewport.scales.lastIndex else 3) }
    var origin by rememberSaveable(scale) {
        mutableLongStateOf(TimelineViewport.around(dayStart,dayEnd,state.position,TimelineViewport.scales[scale]*60_000L).start)
    }
    val regularViewport = remember(dayStart, dayEnd, origin, scale) {
        TimelineViewport.around(dayStart,dayEnd,origin+TimelineViewport.scales[scale]*30_000L,TimelineViewport.scales[scale]*60_000L)
    }
    val viewport = clipPreview?.viewport ?: regularViewport
    var preview by remember { mutableStateOf<Long?>(null) }
    var dragOrigin by remember { mutableLongStateOf(origin) }
    var dragPosition by remember { mutableLongStateOf(state.position) }
    var totalDrag by remember { mutableFloatStateOf(0f) }
    val current=preview ?: state.position
    val cursorSecond = Math.floorDiv(current, 1000L)
    val cursorText = remember(cursorSecond, state.zone) {
        Instant.ofEpochSecond(cursorSecond).atZone(state.zone).format(CursorTimeFormat)
    }
    val latestSeek by rememberUpdatedState(seek)
    val latestPosition by rememberUpdatedState(state.position)
    val latestWindow by rememberUpdatedState(visibleWindow)
    val latestScrubbing by rememberUpdatedState(onScrubbing)
    val labelColor = if (fullscreen) Color(0xFFD7E3F3) else Muted
    val tickColor = if (fullscreen) Color(0xFF8295AE) else Outline
    val availableColor = if (fullscreen) Color(0xFF69A9EB) else Accent
    val cursorColor = if (fullscreen) Color(0xFFF4F8FF) else Accent
    val density=LocalDensity.current
    val paint=remember(density, fullscreen){android.graphics.Paint(android.graphics.Paint.ANTI_ALIAS_FLAG).apply {
        color = if (fullscreen) android.graphics.Color.rgb(196, 211, 229) else android.graphics.Color.rgb(100,116,139)
        textSize=with(density){10.dp.toPx()}
    }}
    val lanes = clipPreview?.cameras ?: state.selected
    val available = clipPreview?.ranges ?: state.ranges
    val intervals = remember(lanes, available) {
        lanes.map { id -> available[id].orEmpty().map { it.start to it.end } }
    }
    val highlight = clipPreview?.selection
    val highlightedRows = highlight?.cameraIds?.map(lanes::indexOf)?.filter { it >= 0 }.orEmpty()
    // This modifier is not recreated on every 10 Hz clock update. Size and
    // display facts invalidate the drawing cache independently of the cursor.
    val zone = state.zone
    val staticDrawing = remember(viewport, intervals, zone, paint, fullscreen, tickColor, availableColor, highlight, highlightedRows) {
        Modifier.drawWithCache {
            val tickY = 19.dp.toPx()
            val textY = 13.dp.toPx()
            val line = 1.dp.toPx()
            val laneBase = 27.dp.toPx()
            val laneStep = 20.dp.toPx()
            val laneHeight = 14.dp.toPx()
            val labels = viewport.ticks((size.width / 56.dp.toPx()).toInt().coerceAtLeast(2)).map { time ->
                val x = viewport.fraction(time) * size.width
                val local = Instant.ofEpochMilli(time).atZone(zone)
                val label = local.format(if (local.hour == 0 && local.minute == 0) TickDateFormat else TickTimeFormat)
                val textWidth = paint.measureText(label)
                Triple(x, (x-textWidth/2).coerceIn(0f, (size.width-textWidth).coerceAtLeast(0f)), label)
            }
            val spans = projectedTimelineSpans(viewport, size.width, intervals)
            val trackColor = tickColor.copy(alpha = if (fullscreen) .35f else .6f)
            val recordColor = availableColor.copy(alpha = if (fullscreen) .78f else .65f)
            val selectionStart = highlight?.let { viewport.fraction(it.start) * size.width } ?: 0f
            val selectionWidth = highlight?.let { (viewport.fraction(it.end) - viewport.fraction(it.start)) * size.width } ?: 0f
            onDrawBehind {
                labels.forEach { (x, _, _) -> drawLine(tickColor, Offset(x,tickY), Offset(x,size.height),line) }
                drawIntoCanvas { canvas ->
                    labels.forEach { (_,x,label) -> canvas.nativeCanvas.drawText(label,x,textY,paint) }
                }
                intervals.indices.forEach { row ->
                    drawRect(trackColor,Offset(0f,laneBase+row*laneStep),Size(size.width,laneHeight))
                }
                if (selectionWidth > 0) highlightedRows.forEach { row -> drawRect(availableColor.copy(alpha=.22f),
                    Offset(selectionStart,laneBase+row*laneStep),Size(selectionWidth,laneHeight)) }
                spans.forEach { span ->
                    drawRect(recordColor,Offset(span.left,laneBase+span.row*laneStep),Size(span.width,laneHeight))
                }
                if (selectionWidth > 0) drawRect(availableColor,Offset(selectionStart,line/2),
                    Size(selectionWidth,(laneBase+(intervals.lastIndex.coerceAtLeast(0))*laneStep+laneHeight-line/2).coerceAtMost(size.height)),style=Stroke(line))
            }
        }
    }
    val previewing = preview != null
    val follow = !previewing && (state.position < regularViewport.start || state.position >= regularViewport.end)
    LaunchedEffect(regularViewport, follow) {
        if (follow) origin=regularViewport.centred(latestPosition).start
    }
    LaunchedEffect(regularViewport.start,regularViewport.end,previewing) {
        if(!previewing)latestWindow(regularViewport.start,regularViewport.end)
    }
    Column {
        if (fullscreen && fullscreenControls != null) {
            FullscreenRulerHeader(cursorText, scale, labelColor, fullscreenControls, onScrubbing) { scale = it }
        } else Row(Modifier.fillMaxWidth().height(36.dp),verticalAlignment=Alignment.CenterVertically) {
            Text(cursorText,
                color=labelColor,style=MaterialTheme.typography.labelMedium,modifier=Modifier.weight(1f).testTag("timeline-ruler-time"))
            TextButton(onClick={scale=(scale+1).coerceAtMost(TimelineViewport.scales.lastIndex)},enabled=!readOnly&&scale<TimelineViewport.scales.lastIndex,
                colors = ButtonDefaults.textButtonColors(contentColor = if (fullscreen) labelColor else Accent),
                contentPadding=PaddingValues(0.dp),modifier=Modifier.size(40.dp,36.dp).testTag("timeline-interval-decrease")){Text("−")}
            val minutes=clipPreview?.let { (it.viewport.span/60_000).toInt() } ?: TimelineViewport.scales[scale]
            Text(stringResource(if(minutes>=60)R.string.timeline_hours else R.string.timeline_minutes,if(minutes>=60)minutes/60 else minutes),
                color=labelColor,style=MaterialTheme.typography.labelMedium,textAlign=TextAlign.Center,modifier=Modifier.width(52.dp).testTag("timeline-interval"))
            TextButton(onClick={scale=(scale-1).coerceAtLeast(0)},enabled=!readOnly&&scale>0,
                colors = ButtonDefaults.textButtonColors(contentColor = if (fullscreen) labelColor else Accent),
                contentPadding=PaddingValues(0.dp),modifier=Modifier.size(40.dp,36.dp).testTag("timeline-interval-increase")){Text("+")}
        }
        Row(Modifier.fillMaxWidth()) {
            if (!fullscreen) Column(Modifier.width(82.dp).padding(top=24.dp)) {
                lanes.forEach { id ->
                    Box(Modifier.height(20.dp),contentAlignment=Alignment.CenterStart) {
                        Text(cameras.find{it.id==id}?.name.orEmpty(),maxLines=1,overflow=TextOverflow.Ellipsis,
                            color=Muted,style=MaterialTheme.typography.labelSmall,modifier=Modifier.padding(end=6.dp))
                    }
                }
            }
            Box(Modifier.weight(1f).height((24+lanes.size.coerceAtLeast(1)*20).dp).testTag(if(clipPreview!=null)"clip-timeline-ranges" else "timeline-ranges")
                .pointerInput(viewport,intervals,readOnly) {
                    if(readOnly)return@pointerInput
                    detectTapGestures { point ->
                        val row=((point.y-24.dp.toPx())/20.dp.toPx()).toInt().coerceIn(0,(intervals.size-1).coerceAtLeast(0))
                        val ranges=intervals.getOrNull(row).orEmpty()
                        latestSeek(viewport.hit(point.x/size.width,size.width.toFloat(),ranges))
                    }
                }
                .pointerInput(viewport.dayStart,viewport.span,readOnly) {
                    if(readOnly)return@pointerInput
                    detectDragGestures(onDragStart={dragOrigin=origin;dragPosition=latestPosition;totalDrag=0f;preview=latestPosition;latestScrubbing(true)},
                        onDragCancel={origin=dragOrigin;preview=null;latestScrubbing(false)},
                        onDragEnd={preview?.let(latestSeek);preview=null;latestScrubbing(false)}) { change, amount ->
                        change.consume();totalDrag+=amount.x
                        val delta=(-totalDrag/size.width*viewport.span).toLong()
                        val initial=TimelineViewport(dayStart,dayEnd,dragOrigin,viewport.span)
                        origin=initial.shifted(delta).start
                        preview=dragPosition+origin-dragOrigin
                    }
                }) {
                Spacer(Modifier.matchParentSize().graphicsLayer().then(staticDrawing))
                Canvas(Modifier.matchParentSize()) {
                    val position = preview ?: latestPosition
                    if(position in viewport.start..viewport.end) {
                        val x=viewport.fraction(position)*size.width
                        drawLine(cursorColor,Offset(x,18.dp.toPx()),Offset(x,size.height),2.dp.toPx())
                    }
                }
            }
        }
    }
}

@Composable
private fun FullscreenRulerHeader(time: String, scale: Int, labelColor: Color, controls: @Composable () -> Unit,
                                  holding: (Boolean) -> Unit, setScale: (Int) -> Unit) {
    var expanded by remember { mutableStateOf(false) }
    fun dismiss() { expanded = false; holding(false) }
    BoxWithConstraints(Modifier.fillMaxWidth().testTag("timeline-fullscreen-toolbar")) {
        val shownTime = if (maxWidth >= 410.dp) time else time.substringAfter(" ")
        val showCaret = maxWidth >= 310.dp
        @Composable fun interval(minutes: Int) = stringResource(
            if (minutes >= 60) R.string.timeline_hours else R.string.timeline_minutes,
            if (minutes >= 60) minutes / 60 else minutes)
        val span = interval(TimelineViewport.scales[scale])
        Row(Modifier.fillMaxWidth().heightIn(min = 48.dp), verticalAlignment = Alignment.CenterVertically) {
            Box(Modifier.weight(1f), contentAlignment = Alignment.CenterStart) {
                Text(shownTime, color = labelColor, maxLines = 1, overflow = TextOverflow.Clip,
                    style = MaterialTheme.typography.labelMedium,
                    modifier = Modifier.testTag("timeline-ruler-time").semantics { contentDescription = time })
            }
            controls()
            Box(Modifier.weight(1f), contentAlignment = Alignment.CenterEnd) {
                val label = stringResource(R.string.timeline_interval_label)
                TextButton(onClick = { expanded = true; holding(true) }, contentPadding = PaddingValues(horizontal = 2.dp),
                    modifier = Modifier.testTag("timeline-interval").semantics { contentDescription = "$label: $span" }) {
                    Text(span, color = labelColor, maxLines = 1, style = MaterialTheme.typography.labelMedium)
                    if (showCaret) Text(" ▾", color = labelColor, style = MaterialTheme.typography.labelSmall)
                }
                DropdownMenu(expanded, ::dismiss) {
                    TimelineViewport.scales.forEachIndexed { index, minutes ->
                        DropdownMenuItem(text = { Text(interval(minutes), color = if (index == scale) Accent else Color.Unspecified) },
                            onClick = { setScale(index); dismiss() })
                    }
                }
            }
        }
    }
}
