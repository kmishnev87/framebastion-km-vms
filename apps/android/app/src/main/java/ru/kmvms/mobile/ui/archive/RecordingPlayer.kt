package ru.kmvms.mobile.ui.archive

import android.app.Activity
import androidx.activity.compose.BackHandler
import androidx.compose.animation.AnimatedVisibility
import androidx.compose.animation.fadeIn
import androidx.compose.animation.fadeOut
import androidx.compose.foundation.background
import androidx.compose.foundation.layout.*
import androidx.compose.foundation.shape.RoundedCornerShape
import androidx.compose.material.icons.Icons
import androidx.compose.material.icons.automirrored.filled.ArrowBack
import androidx.compose.material.icons.filled.PlayArrow
import androidx.compose.material3.*
import androidx.compose.runtime.*
import androidx.compose.ui.Alignment
import androidx.compose.ui.Modifier
import androidx.compose.ui.graphics.Color
import androidx.compose.ui.layout.onSizeChanged
import androidx.compose.ui.platform.LocalContext
import androidx.compose.ui.platform.LocalDensity
import androidx.compose.ui.platform.testTag
import androidx.compose.ui.res.stringResource
import androidx.compose.ui.semantics.semantics
import androidx.compose.ui.semantics.contentDescription
import androidx.compose.ui.unit.dp
import kotlinx.coroutines.delay
import androidx.core.view.WindowCompat
import androidx.core.view.WindowInsetsCompat
import androidx.core.view.WindowInsetsControllerCompat
import androidx.lifecycle.Lifecycle
import androidx.lifecycle.LifecycleEventObserver
import androidx.lifecycle.compose.LocalLifecycleOwner
import androidx.lifecycle.compose.collectAsStateWithLifecycle
import androidx.media3.common.util.UnstableApi
import ru.kmvms.mobile.R
import ru.kmvms.mobile.archive.ArchivePlaybackSession
import ru.kmvms.mobile.archive.Recording
import ru.kmvms.mobile.data.NasApi
import ru.kmvms.mobile.media.VideoStatus
import ru.kmvms.mobile.ui.live.SpeakerIcon
import ru.kmvms.mobile.ui.live.VideoSurface

@UnstableApi
@Composable fun RecordingPlayer(api: NasApi, recording: Recording, initialPosition: Long, savePosition: (Long) -> Unit,
                                close: () -> Unit, immersive: (Boolean) -> Unit) {
    val context=LocalContext.current
    val playback=remember(api, recording.identityKey) { ArchivePlaybackSession(context,api,recording,initialPosition) }
    val video by playback.video.collectAsStateWithLifecycle()
    val position by playback.position.collectAsStateWithLifecycle()
    val playLabel=stringResource(if(position.playing)R.string.pause else R.string.play)
    val lifecycle=LocalLifecycleOwner.current.lifecycle
    var sound by remember { mutableStateOf(false) }
    var scrub by remember(playback) { mutableStateOf<Float?>(null) }
    var lastScrub by remember(playback) { mutableFloatStateOf(0f) }
    var controls by remember(playback) { mutableStateOf(true) }
    var activity by remember(playback) { mutableIntStateOf(0) }
    var skippedRight by remember(playback) { mutableStateOf<Boolean?>(null) }
    var skipRevision by remember(playback) { mutableIntStateOf(0) }
    var zoomed by remember(playback) { mutableStateOf(false) }
    var zoomReset by remember(playback) { mutableIntStateOf(0) }
    fun reveal() { controls = true; activity++ }
    val dragging = scrub != null
    LaunchedEffect(controls, activity, dragging, video.status == VideoStatus.FAILED) {
        if (controls && !dragging && video.status != VideoStatus.FAILED) { delay(5_000); controls = false }
    }
    LaunchedEffect(skipRevision) { if (skipRevision != 0) { delay(650); skippedRight = null } }
    SideEffect { playback.player.volume=if(sound)1f else 0f }
    LaunchedEffect(Unit) { immersive(true) }
    BackHandler { close() }
    DisposableEffect(playback,lifecycle) {
        val observer=LifecycleEventObserver { _,_ -> playback.foreground(lifecycle.currentState.isAtLeast(Lifecycle.State.STARTED)) }
        lifecycle.addObserver(observer)
        onDispose { lifecycle.removeObserver(observer); savePosition(playback.close()); immersive(false) }
    }
    DisposableEffect(context) {
        val bars=(context as? Activity)?.window?.let { WindowCompat.getInsetsController(it,it.decorView) }
        bars?.systemBarsBehavior=WindowInsetsControllerCompat.BEHAVIOR_SHOW_TRANSIENT_BARS_BY_SWIPE
        bars?.hide(WindowInsetsCompat.Type.systemBars())
        onDispose { bars?.show(WindowInsetsCompat.Type.systemBars()) }
    }
    Box(Modifier.fillMaxSize().background(Color.Black)) {
        VideoSurface(playback.player,video,playback::retry,Modifier.fillMaxSize(),zoomable=true,onTap=::reveal,
            onArchiveSeek={ right -> if (playback.skip(right)) {
                skippedRight = right
                skipRevision++
                activity++
            } }, resetZoomRequest=zoomReset,onZoomChanged={zoomed=it})
        AnimatedVisibility(controls,Modifier.align(Alignment.TopStart).padding(10.dp),enter=fadeIn(),exit=fadeOut()) {
            IconButton(onClick=close,modifier=Modifier.background(Color(0xAA233044),RoundedCornerShape(12.dp))) {
                Icon(Icons.AutoMirrored.Filled.ArrowBack,stringResource(R.string.back),tint=Color.White)
            }
        }
        AnimatedVisibility(controls,Modifier.align(Alignment.TopEnd).padding(10.dp),enter=fadeIn(),exit=fadeOut()) {
            Row(horizontalArrangement=Arrangement.spacedBy(8.dp)) {
                if (zoomed) IconButton(onClick={zoomReset++;reveal()},modifier=Modifier.background(Color(0xAA233044),RoundedCornerShape(12.dp))
                    .semantics { contentDescription="1×" }) { Text("1×",color=Color.White) }
                IconButton(onClick={sound=!sound;reveal()},modifier=Modifier.background(Color(0xAA233044),RoundedCornerShape(12.dp))) {
                    SpeakerIcon(sound,Color.White)
                }
            }
        }
        val step = skippedRight
        Box(Modifier.align(Alignment.Center).fillMaxWidth(.58f)) {
            AnimatedVisibility(step != null,Modifier.align(if(step == true)Alignment.CenterEnd else Alignment.CenterStart),
                enter=fadeIn(),exit=fadeOut()) {
                Text(stringResource(R.string.archive_seek_step,if(step == true) "+" else "−"),
                    color=Color.White,modifier=Modifier.background(Color(0xCC233044),RoundedCornerShape(12.dp))
                        .padding(horizontal=14.dp,vertical=8.dp).testTag("archive-skip-feedback"))
            }
        }
        AnimatedVisibility(controls,Modifier.align(Alignment.BottomCenter),enter=fadeIn(),exit=fadeOut()) {
            Row(Modifier.fillMaxWidth().background(Color(0xBA233044)).navigationBarsPadding().padding(8.dp)
                .testTag("archive-controls"),verticalAlignment=Alignment.CenterVertically) {
                IconButton(onClick={playback.toggle();reveal()},modifier=Modifier.testTag("archive-play-pause").semantics{contentDescription=playLabel}) {
                    if(position.playing) Text("Ⅱ",color=Color.White,style=MaterialTheme.typography.titleLarge)
                    else Icon(Icons.Default.PlayArrow,stringResource(R.string.play),tint=Color.White)
                }
                Text(clock(scrub?.toLong() ?: position.position),color=Color.White,style=MaterialTheme.typography.labelMedium,
                    modifier=Modifier.testTag("archive-position"))
                BoxWithConstraints(Modifier.weight(1f).padding(horizontal=8.dp)) {
                    val duration=position.duration.toFloat().coerceAtLeast(1f)
                    var bubblePixels by remember { mutableIntStateOf(0) }
                    val bubble=with(LocalDensity.current) { bubblePixels.toDp() }
                    val fraction=(lastScrub / duration).coerceIn(0f,1f)
                    val x=(maxWidth*fraction-bubble/2).coerceIn(0.dp,(maxWidth-bubble).coerceAtLeast(0.dp))
                    Slider(value=scrub?:position.position.toFloat().coerceIn(0f,duration),
                        onValueChange={scrub=it;lastScrub=it;reveal()},
                        onValueChangeFinished={scrub?.let{playback.seek(it.toLong())};scrub=null;reveal()},
                        valueRange=0f..duration,enabled=position.duration>0 && position.seekable,
                        modifier=Modifier.fillMaxWidth().testTag("archive-seek"))
                    ArchiveFade(dragging,Modifier.offset(x=x,y=(-28).dp)) {
                        Text(clock(lastScrub.toLong()),color=Color.White,style=MaterialTheme.typography.labelMedium,
                            modifier=Modifier.onSizeChanged { bubblePixels=it.width }.background(Color(0xED233044),RoundedCornerShape(9.dp))
                                .padding(horizontal=9.dp,vertical=4.dp).testTag("archive-scrub-time"))
                    }
                }
                Text(clock(position.duration),color=Color.White,style=MaterialTheme.typography.labelMedium)
            }
        }
    }
}

@Composable private fun ArchiveFade(visible: Boolean, modifier: Modifier, content: @Composable () -> Unit) {
    AnimatedVisibility(visible,modifier,enter=fadeIn(),exit=fadeOut()) { content() }
}

fun clock(milliseconds:Long):String {
    val seconds=milliseconds.coerceAtLeast(0)/1000
    return if(seconds>=3600) "%d:%02d:%02d".format(seconds/3600,seconds/60%60,seconds%60) else "%d:%02d".format(seconds/60,seconds%60)
}
