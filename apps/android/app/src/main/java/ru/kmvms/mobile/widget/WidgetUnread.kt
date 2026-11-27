package ru.kmvms.mobile.widget

import android.content.Context
import org.json.JSONObject
import ru.kmvms.mobile.core.ServerAddress
import ru.kmvms.mobile.data.ProfileVault
import ru.kmvms.mobile.data.ServerProfile
import java.util.UUID

data class WidgetUnread(val epoch: String, val revision: Long, val count: Int) {
    fun json() = JSONObject().put("v", 1).put("type", "unread_badge").put("epoch", epoch).put("revision", revision).put("count", count)
    companion object {
        fun parse(value: JSONObject): WidgetUnread {
            require(value.getInt("v") == 1 && value.getString("type") == "unread_badge")
            val epoch = value.getString("epoch").also { require(UUID.fromString(it).toString() == it) }
            val revision = value.getLong("revision").also { require(it >= 1) }
            val count = value.getLong("count").also { require(it in 0..Int.MAX_VALUE.toLong()) }
            return WidgetUnread(epoch, revision, count.toInt())
        }
        fun parse(bytes: ByteArray): WidgetUnread? = runCatching {
            require(bytes.size in 1..512)
            parse(JSONObject(bytes.toString(Charsets.UTF_8)))
        }.getOrNull()
        internal fun fromEventPage(value: JSONObject?, count: Int): WidgetUnread? =
            value?.let { runCatching { parse(it).takeIf { snapshot -> snapshot.count == count } }.getOrNull() }
    }
}

internal enum class EventPageBadge { UPDATE, CURRENT, RESYNC }

internal fun pageBadgeUpdate(current: WidgetUnread?, incoming: WidgetUnread?): EventPageBadge = when {
    current == null || incoming == null || current.epoch != incoming.epoch -> EventPageBadge.RESYNC
    incoming.revision > current.revision -> EventPageBadge.UPDATE
    else -> EventPageBadge.CURRENT
}

internal fun mayInstallBadge(current: WidgetUnread?, value: WidgetUnread, requestEpoch: String?): Boolean =
    if (current != null && current.epoch == value.epoch) current.revision < value.revision
    else current?.epoch == requestEpoch

/** No credentials. A cache belongs to one saved NAS address AND account. */
internal class WidgetUnreadStore(context: Context) {
    private val preferences = context.applicationContext.getSharedPreferences("widget_unread", Context.MODE_PRIVATE)
    private fun identity(profile: ServerProfile) = ServerAddress.parse(profile.address).endpoint("").toString() + "\n" + profile.username
    private fun saved(profile: ServerProfile): JSONObject? = preferences.getString(profile.id, null)?.let { raw ->
        runCatching { JSONObject(raw).takeIf { it.getString("identity") == identity(profile) } }.getOrNull()
    }
    fun get(profile: ServerProfile): WidgetUnread? = synchronized(lock) {
        saved(profile)?.let { runCatching { WidgetUnread.parse(it.getJSONObject("snapshot")) }.getOrNull() }
    }
    fun clear(profileId: String) = synchronized(lock) { preferences.edit().remove(profileId).apply() }
    private fun write(profile: ServerProfile, value: WidgetUnread) {
        preferences.edit().putString(profile.id, JSONObject().put("identity", identity(profile))
            .put("snapshot", value.json()).toString()).apply()
    }
    /** Only a dedicated authenticated request can establish/change the epoch, provided it is still current. */
    fun install(profile: ServerProfile, value: WidgetUnread, requestEpoch: String?): Boolean = synchronized(lock) {
        if (!mayInstallBadge(get(profile), value, requestEpoch)) return@synchronized false
        write(profile, value); true
    }
    fun eventPage(profile: ServerProfile, value: WidgetUnread?): EventPageBadge = synchronized(lock) {
        pageBadgeUpdate(get(profile), value).also { if (it == EventPageBadge.UPDATE) write(profile, requireNotNull(value)) }
    }
    fun receive(profile: ServerProfile, value: WidgetUnread): Boolean = synchronized(lock) {
        if (pageBadgeUpdate(get(profile), value) != EventPageBadge.UPDATE) return@synchronized false
        write(profile, value); true
    }
    companion object { private val lock = Any() }
}

/** The silent packet never enters Android's notification manager. */
internal fun receiveWidgetUnread(context: Context, profile: ServerProfile, value: WidgetUnread): Boolean {
    if (!hasCountWidgets(context, profile.id) || ProfileVault(context).signIn(profile.id) == null) return false
    val store = WidgetUnreadStore(context)
    if (store.get(profile)?.epoch != value.epoch) {
        // A server update/restore can change the counter epoch. Establish it
        // with the authenticated endpoint, not from a possibly delayed push.
        WidgetUnreadSync.enqueue(context, profile.id, replace = false)
        return false
    }
    val accepted = store.receive(profile, value)
    if (accepted) AlertWidgetProvider.refresh(context)
    return accepted
}
