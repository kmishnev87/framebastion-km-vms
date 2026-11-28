package ru.kmvms.mobile.ui.chronology

import android.app.Activity
import androidx.compose.foundation.background
import androidx.compose.foundation.layout.*
import androidx.compose.foundation.shape.RoundedCornerShape
import androidx.compose.material.icons.Icons
import androidx.compose.material.icons.automirrored.filled.ArrowBack
import androidx.compose.material.icons.filled.PlayArrow
import androidx.compose.material3.*
import androidx.compose.runtime.*
import androidx.compose.runtime.saveable.rememberSaveableStateHolder
import androidx.compose.ui.Alignment
import androidx.compose.ui.Modifier
import androidx.compose.ui.graphics.Color
import androidx.compose.ui.platform.LocalContext
import androidx.compose.ui.platform.testTag
import androidx.compose.ui.res.painterResource
import androidx.compose.ui.res.stringResource
import androidx.compose.ui.semantics.contentDescription
import androidx.compose.ui.semantics.CustomAccessibilityAction
import androidx.compose.ui.semantics.customActions
import androidx.compose.ui.semantics.semantics
import androidx.compose.ui.text.style.TextOverflow
import androidx.compose.ui.unit.dp
import androidx.core.view.WindowCompat
import androidx.core.view.WindowInsetsCompat
import androidx.core.view.WindowInsetsControllerCompat
import androidx.media3.common.util.UnstableApi
import kotlinx.coroutines.delay
import ru.kmvms.mobile.R
import ru.kmvms.mobile.chronology.ChronologyController
import ru.kmvms.mobile.chronology.ChronologyState
import ru.kmvms.mobile.core.CameraStep
import ru.kmvms.mobile.ui.live.SpeakerIcon

/** One unobtrusive archive surface for both event navigation and a timeline tile. */
@UnstableApi
@Composable internal fun TimelineFullscreen(controller: ChronologyController, state: ChronologyState, id: Long,
    cameraName: String = "", onCameraSwipe: ((CameraStep) -> Unit)? = null, close: () -> Unit) {
    val context=LocalContext.current
    var sound by remember(id){mutableStateOf(false)}
    var controls by remember(id){mutableStateOf(true)}
    var speeds by remember{mutableStateOf(false)}
    var scrubbing by remember(id) { mutableStateOf(false) }
    var zoomed by remember(id) { mutableStateOf(false) }
    var zoomReset by remember(id) { mutableIntStateOf(0) }
    var lastInteraction by remember(id) { mutableIntStateOf(0) }
    val rulerState = rememberSaveableStateHolder()
    fun touched() { controls = true; lastInteraction++ }
    fun skip(forward: Boolean) { controller.skipTenSeconds(forward); lastInteraction++ }
    val track=controller.track(id)
    SideEffect{track?.player?.volume=if(sound)1f else 0f}
    DisposableEffect(context,track){
        val bars=(context as? Activity)?.window?.let{WindowCompat.getInsetsController(it,it.decorView)}
        bars?.systemBarsBehavior=WindowInsetsControllerCompat.BEHAVIOR_SHOW_TRANSIENT_BARS_BY_SWIPE
        bars?.hide(WindowInsetsCompat.Type.systemBars())
        onDispose{bars?.show(WindowInsetsCompat.Type.systemBars());track?.player?.volume=0f}
    }
    LaunchedEffect(controls, state.running, speeds, scrubbing, lastInteraction) {
        if (controls && state.running && !speeds && !scrubbing) { delay(4000); controls = false }
    }
    val overlay = Color(0xE8233044)
    Box(Modifier.fillMaxSize().background(Color.Black).testTag("timeline-fullscreen-$id")) {
        val backTen = stringResource(R.string.timeline_back_ten_access)
        val forwardTen = stringResource(R.string.timeline_forward_ten_access)
        TimelineVideo(controller, state, id, Modifier.fillMaxSize().semantics {
            customActions = listOf(CustomAccessibilityAction(backTen) { skip(false); true },
                CustomAccessibilityAction(forwardTen) { skip(true); true })
        }, onCameraSwipe, onArchiveSeek = ::skip, resetZoomRequest = zoomReset, onZoomChanged = {
            if (it && !zoomed) touched()
            zoomed = it
        }) {
            controls = !controls
        }
        if(controls) {
            Row(Modifier.align(Alignment.TopCenter).fillMaxWidth().padding(10.dp), verticalAlignment = Alignment.CenterVertically) {
                IconButton(onClick=close,modifier=Modifier.background(overlay,RoundedCornerShape(12.dp))){Icon(Icons.AutoMirrored.Filled.ArrowBack,stringResource(R.string.back),tint=Color.White)}
                Box(Modifier.weight(1f).padding(horizontal = 10.dp), contentAlignment = Alignment.Center) {
                    if (cameraName.isNotBlank()) Text(cameraName, color = Color.White, maxLines = 1, overflow = TextOverflow.Ellipsis,
                        modifier = Modifier.background(overlay, RoundedCornerShape(8.dp)).padding(horizontal = 10.dp, vertical = 5.dp),
                        style = MaterialTheme.typography.labelLarge)
                }
                Row(horizontalArrangement = Arrangement.spacedBy(6.dp)) {
                    if (zoomed) {
                        val reset = stringResource(R.string.timeline_reset_zoom)
                        IconButton(onClick = { zoomReset++; touched() }, modifier = Modifier.background(overlay, RoundedCornerShape(12.dp))
                            .testTag("timeline-reset-zoom").semantics { contentDescription = reset }) { Text("1×", color = Color.White) }
                    }
                    IconButton(onClick={sound=!sound; touched()},modifier=Modifier.background(overlay,RoundedCornerShape(12.dp))){SpeakerIcon(sound,Color.White)}
                }
            }
            Column(Modifier.align(Alignment.BottomCenter).widthIn(max = 960.dp).fillMaxWidth()
                .padding(horizontal = 8.dp, vertical = 4.dp).background(overlay, RoundedCornerShape(12.dp))
                .navigationBarsPadding().padding(horizontal = 10.dp, vertical = 2.dp)
                .testTag("timeline-fullscreen-controls")) {
                rulerState.SaveableStateProvider("fullscreen-timeline-ruler") {
                    TimelineRuler(state.copy(selected = listOf(id)), emptyList(),
                        seek = { controller.seek(it); touched() }, visibleWindow = controller::rangeWindow, fullscreen = true,
                        onScrubbing = { scrubbing = it; touched() }, fullscreenControls = {
                            Row(verticalAlignment = Alignment.CenterVertically) {
                                // Equally wide targets keep Play/Pause centred above the ruler.
                                Box(Modifier.width(48.dp)) {
                                    TextButton(onClick = { speeds = true; touched() }, contentPadding = PaddingValues(4.dp),
                                        modifier = Modifier.fillMaxWidth().testTag("timeline-fullscreen-speed")) {
                                        Text("${state.speed.toString().removeSuffix(".0")}×", color = Color.White)
                                    }
                                    DropdownMenu(speeds, { speeds = false }) {
                                        listOf(.25f, .5f, 1f, 2f, 4f).forEach { speed ->
                                            DropdownMenuItem(text = { Text("${speed.toString().removeSuffix(".0")}×") },
                                                onClick = { controller.speed(speed); speeds = false; touched() })
                                        }
                                    }
                                }
                                val playbackLabel = stringResource(if (state.wantsPlay) R.string.pause else R.string.play)
                                IconButton(onClick = { controller.toggle(); touched() },
                                    modifier = Modifier.width(48.dp).testTag("timeline-fullscreen-play")
                                        .semantics { contentDescription = playbackLabel }) {
                                    if (state.wantsPlay) Text("Ⅱ", color = Color.White, style = MaterialTheme.typography.titleLarge)
                                    else Icon(Icons.Default.PlayArrow, null, tint = Color.White)
                                }
                                IconButton(onClick = { controller.nextRecording(); touched() }, enabled = !state.findingNext,
                                    modifier = Modifier.width(48.dp).testTag("timeline-fullscreen-next-recording")) {
                                    Icon(painterResource(R.drawable.ic_timeline_next), stringResource(R.string.timeline_next_recording),
                                        tint = Color.White)
                                }
                            }
                        })
                }
            }
        }
    }
}
