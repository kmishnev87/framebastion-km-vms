package ru.kmvms.mobile.update

import org.json.JSONArray
import org.json.JSONObject
import java.util.Locale

/** Optional plain text, scoped to the exact artifact/version metadata. */
data class ReleaseNotes(
    val summary: String? = null, val changes: List<String> = emptyList(),
    val summaries: Map<String, String> = emptyMap(), val localizedChanges: Map<String, List<String>> = emptyMap(),
) {
    fun forLocale(locale: Locale): Pair<String?, List<String>> {
        val keys = listOf(locale.toLanguageTag(), locale.language, if (locale.language == "zh") "zh-CN" else "", "en")
        return (keys.firstNotNullOfOrNull(summaries::get) ?: summary) to
            (keys.firstNotNullOfOrNull(localizedChanges::get) ?: changes)
    }

    fun appendTo(target: JSONObject): JSONObject = target.apply {
        summary?.let { put("summary", it) }
        if (changes.isNotEmpty()) put("changelog", JSONArray(changes))
        if (summaries.isNotEmpty()) put("summary_i18n", JSONObject(summaries))
        if (localizedChanges.isNotEmpty()) put("changelog_i18n", JSONObject().also { objectValue ->
            localizedChanges.forEach { (locale, items) -> objectValue.put(locale, JSONArray(items)) }
        })
    }

    companion object {
        private val locales = listOf("en", "ru", "zh", "zh-CN")
        private fun plain(value: Any?, limit: Int) = (value as? String)?.trim()?.takeIf { it.isNotEmpty() && it.length <= limit
            && it.none { char -> char.isISOControl() && char !in listOf('\n', '\t', '\r') } }
        private fun strings(values: JSONArray?) = if (values == null) emptyList() else
            (0 until minOf(values.length(), 20)).mapNotNull { plain(values.opt(it), 400) }

        fun read(value: JSONObject?): ReleaseNotes? {
            if (value == null) return null
            val summaries = value.optJSONObject("summary_i18n")
            val changes = value.optJSONObject("changelog_i18n")
            return ReleaseNotes(plain(value.opt("summary"), 800),
                strings(value.optJSONArray("changelog") ?: value.optJSONArray("breaking_changes")),
                locales.mapNotNull { locale -> plain(summaries?.opt(locale), 800)?.let { locale to it } }.toMap(),
                locales.mapNotNull { locale -> strings(changes?.optJSONArray(locale)).takeIf { it.isNotEmpty() }?.let { locale to it } }.toMap())
                .takeUnless { it.summary == null && it.changes.isEmpty() && it.summaries.isEmpty() && it.localizedChanges.isEmpty() }
        }
    }
}
