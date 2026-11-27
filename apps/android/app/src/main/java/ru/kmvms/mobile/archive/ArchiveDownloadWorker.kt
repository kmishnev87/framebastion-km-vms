package ru.kmvms.mobile.archive

import android.Manifest
import android.app.Notification
import android.app.NotificationChannel
import android.app.NotificationManager
import android.content.Context
import android.content.pm.PackageManager
import android.content.pm.ServiceInfo
import android.os.Build
import android.os.SystemClock
import androidx.core.app.NotificationCompat
import androidx.core.content.ContextCompat
import androidx.work.BackoffPolicy
import androidx.work.Constraints
import androidx.work.CoroutineWorker
import androidx.work.Data
import androidx.work.ForegroundInfo
import androidx.work.NetworkType
import androidx.work.OneTimeWorkRequestBuilder
import androidx.work.WorkManager
import androidx.work.WorkerParameters
import androidx.work.workDataOf
import kotlinx.coroutines.CancellationException
import kotlinx.coroutines.Dispatchers
import kotlinx.coroutines.currentCoroutineContext
import kotlinx.coroutines.ensureActive
import kotlinx.coroutines.withContext
import okhttp3.Request
import org.json.JSONObject
import ru.kmvms.mobile.R
import ru.kmvms.mobile.core.ServerAddress
import ru.kmvms.mobile.data.ApiProblem
import ru.kmvms.mobile.data.NasApi
import ru.kmvms.mobile.data.NasException
import ru.kmvms.mobile.data.ProfileVault
import ru.kmvms.mobile.data.ServerProfile
import java.io.File
import java.io.IOException
import java.security.MessageDigest
import java.util.UUID
import java.util.concurrent.TimeUnit

internal sealed interface ArchiveDownloadSource {
    fun data(): Data
    suspend fun authorize(api: NasApi, defaultName: String): ArchiveDownloadGrant

    data class Recording(val identity: JSONObject, val query: String) : ArchiveDownloadSource {
        override fun data(): Data = workDataOf("recording" to identity.toString(), "query" to query)
        override suspend fun authorize(api: NasApi, defaultName: String): ArchiveDownloadGrant {
            val request = JSONObject(identity.toString()).put("action", "download")
            val value = api.json("api/recordings/media-token", "POST", request) as JSONObject
            return ArchiveDownloadGrant("api/recordings/download?$query", value.getString("media_token"), defaultName)
        }
    }

    data class Clip(val clip: String, val ready: Boolean) : ArchiveDownloadSource {
        override fun data(): Data = workDataOf("clip" to clip, "manifest_ready" to ready)
        override suspend fun authorize(api: NasApi, defaultName: String): ArchiveDownloadGrant {
            val archive = ArchiveApi(api)
            val value = try { archive.downloadToken(clip) } catch (error: NasException) {
                if (error.httpStatus != 409 || ready) throw error
                archive.manifest(clip)
                archive.downloadToken(clip)
            }
            return ArchiveDownloadGrant("api/archive/exports/$clip/file", value.getString("media_token"),
                nameForDownloads(value.getString("filename")))
        }
    }

    companion object {
        fun read(data: Data): ArchiveDownloadSource? {
            data.getString("clip")?.let { return Clip(it, data.getBoolean("manifest_ready", false)) }
            val identity = data.getString("recording") ?: return null
            val query = data.getString("query") ?: return null
            return Recording(JSONObject(identity), query)
        }
    }
}

// Never persisted in WorkManager or written to the private transfer checkpoint.
internal class ArchiveDownloadGrant(val endpoint: String, val token: String, val filename: String)

class ArchiveDownloadWorker(context: Context, parameters: WorkerParameters) : CoroutineWorker(context, parameters) {
    private val notifications = context.getSystemService(NotificationManager::class.java)
    private val notificationId = (id.hashCode() and 0x1fffffff) or 0x40000000
    private val resultId = notificationId xor 0x20000000

    override suspend fun doWork(): Result = withContext(Dispatchers.IO) {
        val vault = ProfileVault(applicationContext)
        val profileId = inputData.getString("profile") ?: return@withContext Result.failure()
        val binding = inputData.getString("binding") ?: return@withContext Result.failure()
        val source = ArchiveDownloadSource.read(inputData) ?: return@withContext Result.failure()
        val fallbackName = inputData.getString("filename") ?: return@withContext Result.failure()
        val directory = File(applicationContext.filesDir, "archive-downloads")
        val metadata = File(directory, "$id.state")
        fun publication(workId: UUID, fileName: String) = ArchiveDownloadJournal(
            File(directory, "$workId.publish"), archiveDownloadDestination(applicationContext, workId, fileName),
        )
        val journal = publication(id, fallbackName)

        fun fail(reason: Int): Result {
            runCatching { journal.discardPending() }
            metadata.delete()
            resultNotice(fallbackName, reason)
            return Result.failure(workDataOf("message" to reason))
        }

        fun checkBinding(): ServerProfile? = vault.profiles().find { it.id == profileId && binding(it.address, it.username) == binding }
        fun completed(name: String): Result {
            metadata.delete()
            resultNotice(name, R.string.archive_download_done)
            return Result.success()
        }

        try {
            val profile = checkBinding() ?: return@withContext fail(R.string.archive_download_access)
            val saved = vault.signIn(profileId) ?: return@withContext fail(R.string.archive_download_access)
            val own = currentCoroutineContext()
            own.ensureActive()
            if (!directory.isDirectory && !directory.mkdirs() && !directory.isDirectory)
                return@withContext fail(R.string.archive_download_storage)
            journal.publishIfReady { own.ensureActive() }?.let { return@withContext completed(it) }
            val manager = WorkManager.getInstance(applicationContext)
            pruneExpiredDownloads(directory, isTerminal = { workId ->
                workId != id && runCatching {
                    manager.getWorkInfoById(workId).get(1, TimeUnit.SECONDS)?.state?.isFinished != false
                }.getOrDefault(false)
            }, discardPending = { workId -> runCatching { publication(workId, "archive.mkv").discardPending() } })
            setupNotificationChannel()
            notifications.cancel(resultId)
            val foreground = try {
                val notice = progressNotice(fallbackName, 0, 0)
                val info = if (Build.VERSION.SDK_INT >= 29)
                    ForegroundInfo(notificationId, notice, ServiceInfo.FOREGROUND_SERVICE_TYPE_DATA_SYNC)
                else ForegroundInfo(notificationId, notice)
                setForeground(info)
                true
            } catch (cancelled: CancellationException) { throw cancelled }
            catch (_: IllegalStateException) {
                // If the OS will not promote a delayed attempt, ordinary WM
                // still has a time slice. Its cancellation keeps the good prefix.
                false
            }
            val api = NasApi(ServerAddress.parse(profile.address), profileId).apply {
                useSession(saved.access)
                sessionUser(profile.username)
                allowSessionRenewal({ vault.signIn(profileId) }, { expected, token -> vault.renewAccess(profileId, expected, token) })
            }
            val transport = api.mediaClient.newBuilder().callTimeout(0, TimeUnit.SECONDS).build()
            val transfer = journal.openTransfer(metadata)
            var lastProgress = 0L
            val (bytes, finalName) = withArchiveDownloadGrant(
                authorize = {
                    own.ensureActive()
                    if (checkBinding() == null || vault.signIn(profileId) == null)
                        throw NasException(ApiProblem.AUTHENTICATION)
                    source.authorize(api, fallbackName)
                },
                attempt = { grant ->
                    val copied = transfer.copy({ offset, tag ->
                        val delimiter = if ('?' in grant.endpoint) '&' else '?'
                        val url = api.address.endpoint(grant.endpoint + delimiter + "media_token=" + encode(grant.token))
                        val request = Request.Builder().url(url.toASCIIString()).header("Accept-Encoding", "identity")
                        if (offset > 0) request.header("Range", "bytes=$offset-").header("If-Range", checkNotNull(tag))
                        transport.newCall(request.build()).execute()
                    }) { received, total ->
                        own.ensureActive()
                        val now = SystemClock.elapsedRealtime()
                        if (foreground && now - lastProgress >= 800) {
                            lastProgress = now
                            if (canNotify()) notifications.notify(notificationId, progressNotice(grant.filename, received, total))
                        }
                    }
                    copied to grant.filename
                },
            )
            journal.seal(bytes, finalName, transfer.verifiedHash)
            own.ensureActive()
            if (checkBinding() == null || vault.signIn(profileId) == null) return@withContext fail(R.string.archive_download_access)
            completed(journal.publishIfReady { own.ensureActive() } ?: throw ArchiveDownloadStorage())
        } catch (cancelled: CancellationException) {
            // WorkManager will schedule a new attempt when its network constraint
            // returns; an explicit cancel or sign-out never publishes the prefix.
            throw cancelled
        } catch (_: ArchiveDownloadChanged) {
            fail(R.string.archive_download_changed)
        } catch (_: ArchiveDownloadStorage) {
            fail(R.string.archive_download_storage)
        } catch (_: ArchiveDownloadInvalid) {
            fail(R.string.archive_download_failed)
        } catch (error: ArchiveDownloadHttp) {
            when (error.status) {
                401, 403 -> fail(R.string.archive_download_access)
                404, 410, 416 -> fail(R.string.archive_download_changed)
                409, 429, in 500..599 -> retryOrFail(fallbackName) { fail(R.string.archive_download_failed) }
                else -> fail(R.string.archive_download_failed)
            }
        } catch (error: NasException) {
            when {
                error.problem in setOf(ApiProblem.AUTHENTICATION, ApiProblem.FORBIDDEN, ApiProblem.SAVED_SIGN_IN) ->
                    fail(R.string.archive_download_access)
                error.httpStatus in setOf(404, 410) -> fail(R.string.archive_download_changed)
                error.problem in setOf(ApiProblem.CONNECTION, ApiProblem.RATE_LIMIT) ||
                    (source is ArchiveDownloadSource.Recording && error.httpStatus == 409) ||
                    (error.httpStatus ?: 0) in 500..599 ->
                    retryOrFail(fallbackName) { fail(R.string.archive_download_failed) }
                else -> fail(R.string.archive_download_failed)
            }
        } catch (_: IOException) {
            if (isStopped) Result.retry() else retryOrFail(fallbackName) { fail(R.string.archive_download_failed) }
        } catch (_: SecurityException) {
            fail(R.string.archive_download_storage)
        }
    }

    private inline fun retryOrFail(name: String, fail: () -> Result): Result {
        if (runAttemptCount >= 12) return fail()
        resultNotice(name, R.string.archive_download_waiting)
        return Result.retry()
    }

    private fun setupNotificationChannel() {
        notifications.createNotificationChannel(NotificationChannel(CHANNEL,
            applicationContext.getString(R.string.archive_download_channel), NotificationManager.IMPORTANCE_LOW))
    }

    private fun canNotify() = Build.VERSION.SDK_INT < 33 ||
        ContextCompat.checkSelfPermission(applicationContext, Manifest.permission.POST_NOTIFICATIONS) == PackageManager.PERMISSION_GRANTED

    private fun progressNotice(name: String, bytes: Long, total: Long): Notification =
        NotificationCompat.Builder(applicationContext, CHANNEL)
            .setSmallIcon(android.R.drawable.stat_sys_download).setContentTitle(name)
            .setContentText(applicationContext.getString(R.string.archive_download_active))
            .setVisibility(NotificationCompat.VISIBILITY_PRIVATE)
            .setOnlyAlertOnce(true).setOngoing(true).setProgress(100, if (total > 0) (bytes.toDouble() * 100 / total).toInt() else 0, total <= 0)
            .addAction(0, applicationContext.getString(R.string.cancel),
                WorkManager.getInstance(applicationContext).createCancelPendingIntent(id))
            .build()

    private fun resultNotice(name: String, status: Int) {
        if (!canNotify()) return
        setupNotificationChannel()
        notifications.notify(resultId, NotificationCompat.Builder(applicationContext, CHANNEL)
            .setSmallIcon(if (status == R.string.archive_download_waiting) android.R.drawable.stat_sys_download
                else android.R.drawable.stat_sys_download_done)
            .setVisibility(NotificationCompat.VISIBILITY_PRIVATE)
            .setContentTitle(name).setContentText(applicationContext.getString(status))
            .setOnlyAlertOnce(true).setAutoCancel(true).build())
    }

    companion object {
        private const val CHANNEL = "archive_downloads"
        private fun binding(address: String, username: String) = MessageDigest.getInstance("SHA-256")
            .digest((address + "\u0000" + username).toByteArray(Charsets.UTF_8)).joinToString("") { "%02x".format(it) }
        private fun tag(profileId: String) = "archive-downloads:$profileId"

        internal fun enqueue(context: Context, api: NasApi, source: ArchiveDownloadSource, filename: String): UUID {
            val profileId = requireNotNull(api.profileId)
            val profile = requireNotNull(ProfileVault(context).profiles().find { it.id == profileId })
            require(profile.address == api.address.toString())
            val data = Data.Builder().putAll(source.data()).putString("profile", profileId)
                .putString("binding", binding(profile.address, profile.username)).putString("filename", nameForDownloads(filename))
                .build()
            val work = OneTimeWorkRequestBuilder<ArchiveDownloadWorker>()
                .setInputData(data).addTag(tag(profileId))
                .setConstraints(Constraints.Builder().setRequiredNetworkType(NetworkType.NOT_ROAMING).build())
                .setBackoffCriteria(BackoffPolicy.LINEAR, 15, TimeUnit.SECONDS)
                .build()
            WorkManager.getInstance(context).enqueue(work)
            return work.id
        }

        internal fun cancelProfile(context: Context, profileId: String) {
            WorkManager.getInstance(context).cancelAllWorkByTag(tag(profileId))
        }
    }
}
