package ru.kmvms.mobile.ui.archive

import android.Manifest
import android.content.pm.PackageManager
import android.os.Build
import android.text.format.Formatter
import androidx.activity.compose.rememberLauncherForActivityResult
import androidx.activity.result.contract.ActivityResultContracts
import androidx.compose.foundation.layout.*
import androidx.compose.foundation.lazy.LazyColumn
import androidx.compose.foundation.lazy.items
import androidx.compose.foundation.lazy.rememberLazyListState
import androidx.compose.foundation.BorderStroke
import androidx.compose.foundation.shape.RoundedCornerShape
import androidx.compose.material.icons.Icons
import androidx.compose.material.icons.automirrored.filled.ArrowBack
import androidx.compose.material.icons.filled.Refresh
import androidx.compose.material3.*
import androidx.compose.runtime.*
import androidx.compose.runtime.saveable.rememberSaveable
import androidx.compose.ui.Alignment
import androidx.compose.ui.Modifier
import androidx.compose.ui.graphics.Color
import androidx.compose.ui.platform.LocalContext
import androidx.compose.ui.platform.testTag
import androidx.compose.ui.res.stringResource
import androidx.compose.ui.semantics.semantics
import androidx.compose.ui.semantics.testTagsAsResourceId
import androidx.compose.ui.text.font.FontWeight
import androidx.compose.ui.unit.dp
import androidx.core.content.ContextCompat
import androidx.lifecycle.compose.collectAsStateWithLifecycle
import androidx.lifecycle.compose.LocalLifecycleOwner
import androidx.lifecycle.Lifecycle
import androidx.lifecycle.LifecycleEventObserver
import kotlinx.coroutines.CancellationException
import kotlinx.coroutines.launch
import ru.kmvms.mobile.R
import ru.kmvms.mobile.archive.*
import ru.kmvms.mobile.ui.Muted
import java.time.ZoneId
import java.time.format.DateTimeFormatter

val LocalClipNotices = compositionLocalOf<ClipNotices?> { null }

@OptIn(ExperimentalMaterial3Api::class)
@Composable fun ClipsScreen(api: ArchiveApi, cameras: List<ArchiveCamera>, zone: ZoneId,
                            close: () -> Unit, message: (String) -> Unit, initial: ClipDraft? = null, focusId: String? = null,
                            onRangeChange: ((ClipSelection?) -> Unit)? = null, multiCamera: Boolean = false) {
    val notices=LocalClipNotices.current
    val controller=remember(api,notices){ClipsController(api,notices)}
    val state by controller.state.collectAsStateWithLifecycle()
    val context=LocalContext.current
    val lifecycle=LocalLifecycleOwner.current.lifecycle
    val scope=rememberCoroutineScope()
    var tab by rememberSaveable{mutableIntStateOf(if (focusId != null) 1 else 0)}
    var selected by rememberSaveable { mutableStateOf(focusId) }
    val listState = rememberLazyListState()
    var confirmation by remember{mutableStateOf<Clip?>(null)}
    var pending by remember{mutableStateOf<Clip?>(null)}
    var downloading by remember{mutableStateOf(false)}
    val failure=stringResource(R.string.server_error)
    val started=stringResource(R.string.download_started)
    fun download(clip:Clip){ if(downloading)return;downloading=true;scope.launch{
        try {
            val id = downloadClip(context, api, clip)
            message(started)
            scope.launch { archiveDownloadResult(context, id)?.let(message) }
        } catch (cancelled: CancellationException) { throw cancelled }
        catch (_: Exception) { message(failure) }
        finally { downloading = false }
    } }
    val storagePermission=rememberLauncherForActivityResult(ActivityResultContracts.RequestPermission()){granted->
        pending?.let{if(granted)download(it)else message(failure)};pending=null
    }
    LaunchedEffect(state.failures){if(state.failures>0)message(failure)}
    LaunchedEffect(focusId) { if (focusId != null) { tab = 1; selected = focusId; controller.focus(focusId, keep = true) } }
    LaunchedEffect(state.submitted) { state.submitted?.let { tab = 1; selected = it } }
    val selectedIndex = state.items.indexOfFirst { it.id == selected }
    LaunchedEffect(selected, tab, selectedIndex) { if (tab == 1 && selectedIndex >= 0) listState.scrollToItem(selectedIndex) }
    DisposableEffect(controller,lifecycle){
        controller.foreground(lifecycle.currentState.isAtLeast(Lifecycle.State.STARTED))
        val observer=LifecycleEventObserver{_,_->controller.foreground(lifecycle.currentState.isAtLeast(Lifecycle.State.STARTED))}
        lifecycle.addObserver(observer)
        onDispose{lifecycle.removeObserver(observer);controller.close()}
    }
    Column(Modifier.fillMaxSize()) {
        Row(Modifier.fillMaxWidth(),verticalAlignment=Alignment.CenterVertically){
            IconButton(onClick=close){Icon(Icons.AutoMirrored.Filled.ArrowBack,stringResource(R.string.back))}
            Text(stringResource(R.string.clips),style=MaterialTheme.typography.titleLarge,modifier=Modifier.weight(1f))
            IconButton(onClick={controller.refresh()},enabled=!state.loading){Icon(Icons.Default.Refresh,stringResource(R.string.refresh))}
        }
        SecondaryTabRow(selectedTabIndex=tab){
            Tab(selected=tab==0,onClick={tab=0},modifier=Modifier.testTag("clip-create-tab"),text={Text(stringResource(R.string.create_clip))})
            Tab(selected=tab==1,onClick={tab=1},modifier=Modifier.testTag("clip-saved-tab"),text={Text(stringResource(R.string.saved_clips))})
        }
        Box(Modifier.fillMaxWidth().height(6.dp)){if(state.loading||state.working||downloading)LinearProgressIndicator(Modifier.fillMaxWidth())}
        if(tab==0)ClipForm(cameras,zone,state.limits,state.working,initial,api::previewClip,onRangeChange,
            allowMultiple=multiCamera,previewPackage=api::previewPackage,create=controller::createSelected)
        else LazyColumn(Modifier.fillMaxSize(),state=listState,contentPadding=PaddingValues(12.dp),verticalArrangement=Arrangement.spacedBy(8.dp)){
            if(state.items.isEmpty()&&!state.loading)item{Text(stringResource(R.string.no_saved_clips),color=Muted)}
            items(state.items,key={it.id}){clip->Surface(shape=RoundedCornerShape(12.dp),color=Color.White,
                border=if(selected==clip.id)BorderStroke(1.dp,MaterialTheme.colorScheme.primary)else null,
                modifier=Modifier.fillMaxWidth().testTag("clip-row-${clip.id}")){
                Column(Modifier.padding(12.dp),verticalArrangement=Arrangement.spacedBy(6.dp)){
                    Text(clip.title.ifBlank{stringResource(R.string.clip)},fontWeight=FontWeight.SemiBold)
                    Text(clip.packageState?.let { if (it.portableTimeline) stringResource(R.string.clip_portable_title)
                        else stringResource(R.string.clip_package_title,it.selected) } ?: clip.camera,color=Muted,style=MaterialTheme.typography.bodyMedium)
                    clip.start?.let { start -> parseTime(start,zone)?.let { instant ->
                        val beginning=instant.atZone(zone)
                        val ending=clip.end?.let{parseTime(it,zone)}?.atZone(zone)
                        Text(beginning.format(DateTimeFormatter.ofPattern("dd.MM.yyyy HH:mm")) +
                            (ending?.let{" — "+it.format(DateTimeFormatter.ofPattern(if(it.toLocalDate()==beginning.toLocalDate())"HH:mm" else "dd.MM.yyyy HH:mm"))}?:""),
                            style=MaterialTheme.typography.labelMedium,color=Muted)
                    } }
                    ClipFacts(clip)
                    clip.packageState?.let { result ->
                        if(clip.status !in setOf("queued","running","cancelling")) ClipPackageRows(result.items)
                        if(result.portableTimeline && clip.canDownload) Text(stringResource(R.string.clip_portable_open),
                            style=MaterialTheme.typography.labelMedium,color=Muted)
                    }
                    if(clip.gaps>0 && clip.status=="done")Text(stringResource(R.string.clip_has_gaps),style=MaterialTheme.typography.labelMedium,color=Muted)
                    if(clip.status=="failed" && clip.errorCode in setOf("source_missing","invalid_source_recording","insufficient_export_space"))
                        Text(stringResource(if(clip.errorCode=="insufficient_export_space")R.string.clip_no_space else R.string.clip_source_unavailable),
                            style=MaterialTheme.typography.labelMedium,color=MaterialTheme.colorScheme.error)
                    if(clip.status=="running")LinearProgressIndicator(progress={clip.progress.coerceIn(0,100)/100f},modifier=Modifier.fillMaxWidth())
                    if(clip.status in setOf("done","failed","interrupted","cancelled")) Row(Modifier.fillMaxWidth(),horizontalArrangement=Arrangement.spacedBy(8.dp)){
                        OutlinedButton(onClick={
                            if(Build.VERSION.SDK_INT<=28&&ContextCompat.checkSelfPermission(context,Manifest.permission.WRITE_EXTERNAL_STORAGE)!=PackageManager.PERMISSION_GRANTED){pending=clip;storagePermission.launch(Manifest.permission.WRITE_EXTERNAL_STORAGE)}
                            else download(clip)
                        },enabled=clip.canDownload&&!state.working&&!downloading,modifier=Modifier.weight(1f).testTag("download-clip-${clip.id}")){Text(stringResource(if(clip.packageState!=null)R.string.clip_package_download else R.string.download))}
                        OutlinedButton(onClick={confirmation=clip},enabled=!state.working,modifier=Modifier.weight(1f).testTag("delete-clip-${clip.id}")){Text(stringResource(R.string.remove))}
                    }
                    if(clip.canCancel)TextButton(onClick={controller.change(clip,false)},enabled=!state.working){Text(stringResource(R.string.clip_cancel_job))}
                    if(clip.canRetry&&!clip.canCancel)TextButton(onClick={controller.change(clip,true)},enabled=!state.working){Text(stringResource(R.string.clip_retry_job))}
                    if(state.limits?.background==false && clip.status=="queued")TextButton(onClick={controller.generate(clip)},enabled=!state.working){Text(stringResource(R.string.create_clip))}
                }
            }}
            if(state.more)item{OutlinedButton(onClick={controller.refresh(true)},enabled=!state.loading,modifier=Modifier.fillMaxWidth()){Text(stringResource(R.string.load_more))}}
        }
    }
    confirmation?.let{clip->AlertDialog(onDismissRequest={confirmation=null},modifier=Modifier.semantics{testTagsAsResourceId=true},text={Text(stringResource(if(clip.packageState!=null)R.string.clip_package_delete else R.string.delete_clip_confirmation))},
        confirmButton={TextButton(onClick={confirmation=null;controller.delete(clip)},modifier=Modifier.testTag("confirm-delete-clip")){Text(stringResource(R.string.remove))}},
        dismissButton={TextButton(onClick={confirmation=null}){Text(stringResource(R.string.cancel))}})}
}

@Composable internal fun ClipFacts(clip: Clip) {
    val context=LocalContext.current
    if(clip.status=="done") Row(Modifier.fillMaxWidth().testTag("clip-facts-${clip.id}"),horizontalArrangement=Arrangement.spacedBy(12.dp)) {
        Text(stringResource(R.string.clip_size,if(clip.size>0)Formatter.formatShortFileSize(context,clip.size)else"—"),color=Muted,
            style=MaterialTheme.typography.labelMedium,modifier=Modifier.weight(1f).testTag("clip-size-${clip.id}"))
        Text(clip.packageState?.let { stringResource(R.string.clip_package_results,it.ready,it.selected) }
            ?: stringResource(R.string.clip_duration,clipDuration(clip.durationSeconds)),color=Muted,
            style=MaterialTheme.typography.labelMedium,modifier=Modifier.weight(1f).testTag("clip-duration-${clip.id}"))
    } else Text(stringResource(when(clip.status){"queued"->R.string.clip_queued;"running"->R.string.clip_running;
        "cancelling"->R.string.clip_cancelling;"cancelled"->R.string.clip_cancelled;"interrupted"->R.string.clip_interrupted;
        else->R.string.clip_failed}),color=Muted,style=MaterialTheme.typography.labelMedium)
}
