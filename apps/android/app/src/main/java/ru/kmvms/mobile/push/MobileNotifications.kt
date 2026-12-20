package ru.kmvms.mobile.push

import android.Manifest
import android.app.NotificationChannel
import android.app.NotificationManager
import android.app.Notification
import android.app.PendingIntent
import android.content.Context
import android.content.Intent
import android.content.pm.PackageManager
import android.graphics.Bitmap
import android.net.Uri
import android.os.Build
import android.os.Bundle
import android.os.SystemClock
import android.util.LruCache
import android.widget.RemoteViews
import androidx.core.app.NotificationCompat
import androidx.core.app.NotificationManagerCompat
import androidx.core.content.ContextCompat
import ru.kmvms.mobile.AppLocales
import ru.kmvms.mobile.MainActivity
import ru.kmvms.mobile.R
import ru.kmvms.mobile.data.ServerProfile
import ru.kmvms.mobile.ui.events.eventLabels
import ru.kmvms.mobile.events.CameraEventKind
import java.time.ZoneId
import java.time.format.DateTimeFormatter
import org.json.JSONArray
import ru.kmvms.mobile.diagnostics.*

object MobileNotifications {
    const val CHANNEL = "camera-events-v1"
    private const val MISSED_CHANNEL = "missed-events-v1"
    private const val MISSED_ID = 2
    private const val PHOTO_ATTACHED = "ru.kmvms.mobile.push.frame_attached"
    private const val EVENT_NOTIFICATION_ID = 1
    private val lock = Any()
    // NotificationManager publishes updates asynchronously. Close the small
    // window before its returned card carries the new extras as well.
    private val attachedRecently = LruCache<String, Boolean>(256)
    fun allowed(context: Context) = (Build.VERSION.SDK_INT < 33 || ContextCompat.checkSelfPermission(context, Manifest.permission.POST_NOTIFICATIONS) == PackageManager.PERMISSION_GRANTED) && NotificationManagerCompat.from(context).areNotificationsEnabled()
    /** Late alerts never use the audible event channel or create a card per event. */
    internal fun missed(original: Context, profile: ServerProfile, ids: Set<String>) = synchronized(lock) {
        if (ids.isEmpty() || !allowed(original)) return@synchronized
        val context = AppLocales.wrap(original)
        val manager = context.getSystemService(NotificationManager::class.java)
        if (manager.getNotificationChannel(CHANNEL)?.importance == NotificationManager.IMPORTANCE_NONE) return@synchronized
        val history = context.getSharedPreferences("push_delivery_ids", Context.MODE_PRIVATE)
        val prior = JSONArray(history.getString("delivered_v1", "[]"))
        val delivered = (0 until prior.length()).map { prior.getString(it) }
        val fresh = ids.map { "${profile.id}:$it" }.filterNot { it in delivered }
        if (fresh.isEmpty()) return@synchronized
        val tag = "${profile.id}:missed"
        manager.createNotificationChannel(NotificationChannel(
            MISSED_CHANNEL, context.getString(R.string.push_missed_channel), NotificationManager.IMPORTANCE_LOW
        ).apply { setSound(null, null); enableVibration(false) })
        if (manager.getNotificationChannel(MISSED_CHANNEL)?.importance == NotificationManager.IMPORTANCE_NONE) return@synchronized
        val previous = manager.activeNotifications.firstOrNull { it.tag == tag && it.id == MISSED_ID }
        // The system may not have published the preceding card yet during a burst.
        val elapsed = SystemClock.elapsedRealtime()
        val recent = elapsed - history.getLong("batch_time:$tag", -10000L) in 0..2500L
        val count = fresh.size + if (recent) history.getInt("batch_count:$tag", 0) else previous?.notification?.number ?: 0
        val intent = Intent(context, MainActivity::class.java)
            .setData(Uri.parse("kmvms://notification/${profile.id}/history"))
            .addFlags(Intent.FLAG_ACTIVITY_CLEAR_TOP or Intent.FLAG_ACTIVITY_SINGLE_TOP)
        val card = NotificationCompat.Builder(context, MISSED_CHANNEL)
            .setSmallIcon(R.drawable.ic_notification).setContentTitle(profile.name)
            .setContentText(context.getString(R.string.push_missed_count, count))
            .setNumber(count).setAutoCancel(true).setOnlyAlertOnce(true).setSilent(true)
            .setVisibility(NotificationCompat.VISIBILITY_PRIVATE)
            .setContentIntent(PendingIntent.getActivity(context, 0, intent,
                PendingIntent.FLAG_UPDATE_CURRENT or PendingIntent.FLAG_IMMUTABLE))
        manager.notify(tag, MISSED_ID, card.build())
        history.edit().putString("delivered_v1", JSONArray((delivered + fresh).takeLast(256)).toString())
            .putLong("batch_time:$tag", elapsed).putInt("batch_count:$tag", count)
            .putLong("last_received.${profile.id}", System.currentTimeMillis()).apply()
    }

    internal fun show(
        original: Context,
        profile: ServerProfile,
        event: PushEnvelope,
        image: Bitmap? = null,
        manufacturer: String = Build.MANUFACTURER,
        parsedAtElapsed: Long? = null,
    ): Boolean = synchronized(lock) {
        fun log(code: DiagnosticCode) = AppDiagnostics.record(code, DiagnosticArea.PUSH, profile.id, event.eventId, event.cameraId)
        if (!allowed(original)) { log(DiagnosticCode.PUSH_PERMISSION_BLOCKED); return@synchronized false }
        val context = AppLocales.wrap(original)
        val manager = context.getSystemService(NotificationManager::class.java)
        manager.createNotificationChannel(NotificationChannel(CHANNEL, context.getString(R.string.push_channel), NotificationManager.IMPORTANCE_HIGH))
        if (manager.getNotificationChannel(CHANNEL)?.importance == NotificationManager.IMPORTANCE_NONE) {
            log(DiagnosticCode.PUSH_CHANNEL_BLOCKED); return@synchronized false
        }
        val history = context.getSharedPreferences("push_delivery_ids", Context.MODE_PRIVATE)
        val key = "${profile.id}:${event.eventId}"
        val previous = JSONArray(history.getString("delivered_v1", "[]"))
        val delivered = (0 until previous.length()).map { previous.getString(it) }
        if (key in delivered) { log(DiagnosticCode.PUSH_DUPLICATE); return@synchronized false }
        if (event.isOverdue(java.time.Instant.now())) {
            if (!localLiveAttention.watching(profile.id, event.cameraId)) {
                missed(original, profile, setOf(event.eventId))
            } else log(DiagnosticCode.PUSH_LIVE_SUPPRESSED)
            return@synchronized false // A summary never needs a picture or an individual alert.
        }
        val text = if (event.test) context.getString(R.string.push_test_received) else eventLabels(event.kind, event.objects, event.aiCondition).joinToString(" · ") { context.getString(it) } + " · " +
            DateTimeFormatter.ofPattern("HH:mm:ss").withZone(ZoneId.systemDefault()).format(event.occurred)
        val title = if (event.test) profile.name else profile.name + " · " + event.cameraName
        val builder = NotificationCompat.Builder(context, CHANNEL).setSmallIcon(R.drawable.ic_notification)
            .setContentTitle(title).setContentText(text)
            .setCategory(NotificationCompat.CATEGORY_EVENT).setPriority(NotificationCompat.PRIORITY_HIGH)
            .setVisibility(NotificationCompat.VISIBILITY_PRIVATE).setAutoCancel(true).setOnlyAlertOnce(true)
            .setGroup("nas:${profile.id}")
            .addExtras(photoMarker(image != null))
        when {
            image == null -> builder.setStyle(NotificationCompat.BigTextStyle().bigText(text))
            // Verified on EMUI 14.2: the stock expanded card may omit its BigPicture, even ungrouped.
            manufacturer.equals("HUAWEI", ignoreCase = true) -> builder
                .setStyle(NotificationCompat.DecoratedCustomViewStyle())
                .setCustomBigContentView(photoView(context, title, text, image))
            else -> builder.setStyle(NotificationCompat.BigPictureStyle().bigPicture(image).setSummaryText(text))
        }
        if (!event.test) {
            builder.setContentIntent(open(context, profile.id, event.eventId, "open"))
            if (event.cameraId != null) builder
                .addAction(0, context.getString(R.string.push_watch_live), open(context, profile.id, event.eventId, "live"))
                .addAction(0, context.getString(R.string.push_watch_event), open(context, profile.id, event.eventId, "archive"))
        }
        val critical = event.kind in setOf(CameraEventKind.FIRE, CameraEventKind.TAMPER)
        val posted = event.test || critical || !localLiveAttention.watching(profile.id, event.cameraId)
        if (posted) {
            if (runCatching { manager.notify(key, EVENT_NOTIFICATION_ID, builder.build()) }.isFailure) {
                log(DiagnosticCode.PUSH_POST_FAILED); return@synchronized false
            }
            // Means handed to Android, not proof that the person saw a banner.
            AppDiagnostics.record(DiagnosticCode.PUSH_POSTED, DiagnosticArea.PUSH, profile.id, event.eventId,
                event.cameraId, parsedAtElapsed?.let { (SystemClock.elapsedRealtime() - it).toInt() })
        } else log(DiagnosticCode.PUSH_LIVE_SUPPRESSED)
        history.edit().putString("delivered_v1", JSONArray(delivered.takeLast(255) + key).toString()).apply()
        history.edit().putLong("last_received.${profile.id}", System.currentTimeMillis()).apply()
        posted
    }
    private fun photoMarker(attached: Boolean) = Bundle().apply { putBoolean(PHOTO_ATTACHED, attached) }
    private fun photoView(context: Context, title: CharSequence, text: CharSequence, image: Bitmap) =
        RemoteViews(context.packageName, R.layout.notification_event_preview).apply {
            setTextViewText(R.id.notification_event_title, title)
            setTextViewText(R.id.notification_event_text, text)
            setImageViewBitmap(R.id.notification_event_frame, image)
            setContentDescription(R.id.notification_event_frame, context.getString(R.string.event_photo))
        }

    private fun waitingCard(manager: NotificationManager, key: String) = if (attachedRecently.get(key) == true) null else manager.activeNotifications.firstOrNull {
        it.id == EVENT_NOTIFICATION_ID && it.tag == key && it.notification.channelId == CHANNEL &&
            it.notification.extras.containsKey(PHOTO_ATTACHED) && !it.notification.extras.getBoolean(PHOTO_ATTACHED)
    }

    internal fun awaitingPhoto(context: Context, profileId: String, eventId: String): Boolean = synchronized(lock) {
        allowed(context) && waitingCard(context.getSystemService(NotificationManager::class.java), "$profileId:$eventId") != null
    }

    /** Update the existing card only. No new history entry, sound, or restored dismissed card. */
    internal fun attachPhoto(
        original: Context, profileId: String, eventId: String, image: Bitmap,
        manufacturer: String = Build.MANUFACTURER,
    ): Boolean = synchronized(lock) {
        if (!allowed(original)) return@synchronized false
        val context = AppLocales.wrap(original)
        val manager = context.getSystemService(NotificationManager::class.java)
        val key = "$profileId:$eventId"
        val current = waitingCard(manager, key) ?: return@synchronized false
        val title = current.notification.extras.getCharSequence(Notification.EXTRA_TITLE) ?: return@synchronized false
        val text = current.notification.extras.getCharSequence(Notification.EXTRA_TEXT) ?: return@synchronized false
        val builder = Notification.Builder.recoverBuilder(context, current.notification)
            .setOnlyAlertOnce(true)
        if (manufacturer.equals("HUAWEI", ignoreCase = true)) {
            builder.setStyle(Notification.DecoratedCustomViewStyle())
                .setCustomBigContentView(photoView(context, title, text, image))
        } else {
            builder.setStyle(Notification.BigPictureStyle().bigPicture(image).setSummaryText(text))
        }
        val updated = builder.build().apply { extras.putBoolean(PHOTO_ATTACHED, true) }
        if (waitingCard(manager, key)?.postTime != current.postTime) return@synchronized false
        runCatching { manager.notify(key, EVENT_NOTIFICATION_ID, updated) }.isSuccess.also {
            if (it) attachedRecently.put(key, true)
        }
    }
    private fun open(context: Context, profile: String, event: String, action: String): PendingIntent {
        val intent = Intent(context, MainActivity::class.java).setData(Uri.parse("kmvms://notification/$profile/$event/$action"))
            .addFlags(Intent.FLAG_ACTIVITY_CLEAR_TOP or Intent.FLAG_ACTIVITY_SINGLE_TOP)
        return PendingIntent.getActivity(context, 0, intent, PendingIntent.FLAG_UPDATE_CURRENT or PendingIntent.FLAG_IMMUTABLE)
    }
    fun clear(context: Context, profile: String) {
        val manager = context.getSystemService(NotificationManager::class.java)
        manager.activeNotifications.filter { it.tag?.startsWith("$profile:") == true }.forEach { manager.cancel(it.tag, it.id) }
    }
}
