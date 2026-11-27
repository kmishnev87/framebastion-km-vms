package ru.kmvms.mobile.archive

import android.content.Context
import androidx.work.WorkInfo
import androidx.work.WorkManager
import kotlinx.coroutines.flow.first
import ru.kmvms.mobile.R
import java.util.UUID

fun downloadClip(context: Context, api: ArchiveApi, clip: Clip): UUID =
    ArchiveDownloadWorker.enqueue(context, api.api, ArchiveDownloadSource.Clip(clip.id, ready = clip.canDownload),
        clip.filename ?: "KM VMS.mkv")

fun downloadRecording(context: Context, api: ArchiveApi, recording: Recording): UUID {
    require(recording.canDownload)
    return ArchiveDownloadWorker.enqueue(context, api.api,
        ArchiveDownloadSource.Recording(recording.identity(), recording.query()), recording.filename)
}

internal suspend fun archiveDownloadResult(context: Context, id: UUID): String? {
    val info = WorkManager.getInstance(context).getWorkInfoByIdFlow(id)
        .first { it?.state?.isFinished == true } ?: return null
    return when (info.state) {
        WorkInfo.State.CANCELLED -> null
        WorkInfo.State.SUCCEEDED -> context.getString(R.string.archive_download_done)
        else -> context.getString(info.outputData.getInt("message", R.string.archive_download_failed))
    }
}
