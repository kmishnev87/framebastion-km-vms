package ru.kmvms.mobile.push

import android.content.Context

internal const val READY_SIGNAL_AGE_MS = 2 * 60 * 60 * 1000L

/** A distributor may deliver readiness before the text card, even across a process restart. */
internal object PushPhotoSignals {
    private fun prefs(context: Context) = context.getSharedPreferences("push_photo_signals", Context.MODE_PRIVATE)
    private fun key(profile: String, instance: String, event: String) = "$profile:$instance:$event"

    @Synchronized fun remember(context: Context, profile: String, instance: String, event: String) {
        val prefs = prefs(context)
        val now = System.currentTimeMillis()
        val current = key(profile, instance, event)
        val edit = prefs.edit()
        prefs.all.entries.filter { it.key != current }
            .sortedByDescending { it.value as? Long ?: 0 }
            .forEachIndexed { index, (id, stamp) ->
                if (index >= 255 || now - (stamp as? Long ?: 0) !in 0 until READY_SIGNAL_AGE_MS) edit.remove(id)
            }
        edit.putLong(current, now).apply()
    }

    fun has(context: Context, profile: String, instance: String, event: String): Boolean =
        System.currentTimeMillis() - prefs(context).getLong(key(profile, instance, event), 0) in 0 until READY_SIGNAL_AGE_MS

    @Synchronized fun clear(context: Context, profile: String) {
        val prefs = prefs(context)
        val edit = prefs.edit()
        prefs.all.keys.filter { it.startsWith("$profile:") }.forEach(edit::remove)
        edit.apply()
    }
}
