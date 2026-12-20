package ru.kmvms.mobile.widget

import android.app.Activity
import android.content.Context
import androidx.work.*
import kotlinx.coroutines.CancellationException
import kotlinx.coroutines.suspendCancellableCoroutine
import org.json.JSONObject
import org.unifiedpush.android.connector.UnifiedPush
import ru.kmvms.mobile.data.NasApi
import ru.kmvms.mobile.data.ProfileVault
import ru.kmvms.mobile.data.ServerProfile
import ru.kmvms.mobile.push.PushStore
import ru.kmvms.mobile.push.PushUploadWorker
import java.util.concurrent.TimeUnit
import kotlin.coroutines.resume

/** One-shot synchronization at binding/app opening, NEVER a periodic poll. */
class WidgetUnreadSync(context: Context, parameters: WorkerParameters) : CoroutineWorker(context, parameters) {
    override suspend fun doWork(): Result {
        val id = inputData.getString("profile") ?: return Result.failure()
        val vault = ProfileVault(applicationContext)
        val profile = vault.profiles().find { it.id == id } ?: return Result.success()
        val store = PushStore(applicationContext)
        if (vault.signIn(id) == null) {
            WidgetUnreadStore(applicationContext).clear(id)
            AlertWidgetProvider.refresh(applicationContext)
            return Result.success()
        }
        try {
            val initialRevision = store.binding(id)?.revision ?: 0
            val wanted = hasCountWidgets(applicationContext, id)
            val api = alertWidgetClient(applicationContext, AlertWidgetBinding(id, profile.username))
            if (!wanted) {
                val old = store.binding(id) ?: return Result.success()
                if (!old.badgeEnabled && !old.uploadPending) return Result.success()
                val next = store.counter(id, false, old.vapid, expectedRevision = initialRevision) ?: return Result.success()
                if (old.badgeEnabled && !next.transportActive) UnifiedPush.unregister(applicationContext, next.instance)
                if (next.transportActive && next.subscription == null) return Result.success()
                PushUploadWorker.upload(api, next)
                store.uploaded(id, next.revision)
                return Result.success()
            }
            val unread = WidgetUnreadStore(applicationContext)
            val requestEpoch = unread.get(profile)?.epoch
            val config = api.json("api/mobile/push/config?badge=true") as JSONObject
            if (!config.optBoolean("widget_badge_v1")) return Result.failure()
            val vapid = config.getString("vapid_public_key").also { require(it.matches(Regex("[A-Za-z0-9_-]{87}"))) }
            // Recheck after the network request: deletion/sign-out must win.
            if (!hasCountWidgets(applicationContext, id) || vault.signIn(id) == null ||
                vault.profiles().none { it.id == id && it.address == profile.address && it.username == profile.username }) return Result.success()
            val old = store.binding(id)
            if (initialRevision != (old?.revision ?: 0)) return Result.success()
            unread.install(profile, WidgetUnread.parse(config.getJSONObject("unread_badge")), requestEpoch)
            val next = store.counter(id, true, vapid, expectedRevision = initialRevision) ?: return Result.success()
            if (next.subscription == null) UnifiedPush.register(applicationContext, next.instance, vapid = vapid)
            else if (next.uploadPending) {
                PushUploadWorker.upload(api, next)
                store.uploaded(id, next.revision)
            }
            AlertWidgetProvider.refresh(applicationContext)
            return Result.success()
        } catch (cancelled: CancellationException) { throw cancelled }
        catch (_: Exception) {
            // Only failed real work gets bounded backoff; nothing runs when idle.
            return if (runAttemptCount < 4) Result.retry() else Result.failure()
        }
    }
    companion object {
        internal fun fromEvents(context: Context, api: NasApi, profileId: String, value: WidgetUnread?) {
            val profile = ProfileVault(context).profiles().find { it.id == profileId } ?: return
            if (!api.isBoundTo(profile) || !hasCountWidgets(context, profile)) return
            when (WidgetUnreadStore(context).eventPage(profile, value)) {
                EventPageBadge.UPDATE -> AlertWidgetProvider.refresh(context)
                EventPageBadge.CURRENT -> Unit
                EventPageBadge.RESYNC -> enqueue(context, profileId, replace = false)
            }
        }

        fun enqueue(context: Context, profileId: String, replace: Boolean = true) {
            val request = OneTimeWorkRequestBuilder<WidgetUnreadSync>().setInputData(workDataOf("profile" to profileId))
                .setConstraints(Constraints.Builder().setRequiredNetworkType(NetworkType.CONNECTED).build())
                .setBackoffCriteria(BackoffPolicy.EXPONENTIAL, 30, TimeUnit.SECONDS).build()
            WorkManager.getInstance(context).enqueueUniqueWork("widget-unread:$profileId",
                if (replace) ExistingWorkPolicy.REPLACE else ExistingWorkPolicy.KEEP, request)
        }
        fun opened(context: Context) {
            ProfileVault(context).profiles().filter { profile ->
                hasCountWidgets(context, profile.id) || PushStore(context).binding(profile.id)?.let {
                    it.badgeEnabled || (it.uploadPending && !it.transportActive)
                } == true
            }
                .forEach { enqueue(context, it.id) }
            AlertWidgetProvider.refresh(context)
        }
        /** Verify support and a push distributor BEFORE asking the launcher to add the counter. */
        internal suspend fun prepare(activity: Activity, profile: ServerProfile): Boolean {
            val unread = WidgetUnreadStore(activity)
            val requestEpoch = unread.get(profile)?.epoch
            val config = alertWidgetClient(activity, AlertWidgetBinding(profile.id, profile.username))
                .json("api/mobile/push/config?badge=true") as JSONObject
            if (!config.optBoolean("widget_badge_v1")) return false
            val snapshot = WidgetUnread.parse(config.getJSONObject("unread_badge"))
            val available = suspendCancellableCoroutine { continuation ->
                UnifiedPush.tryUseCurrentOrDefaultDistributor(activity) { ready ->
                    if (continuation.isActive) continuation.resume(ready)
                }
            }
            val vault = ProfileVault(activity)
            val current = available && vault.signIn(profile.id) != null && vault.profiles().any {
                it.id == profile.id && it.address == profile.address && it.username == profile.username
            }
            if (current) unread.install(profile, snapshot, requestEpoch)
            return current
        }
    }
}
