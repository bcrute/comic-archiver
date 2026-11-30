package io.github.bcrute.comicarchiver.controller

import org.json.JSONObject
import io.github.bcrute.comicarchiver.words.say

/** Read-only observations, separate from the user's Go admission. No diagnostic strings. */
data class DownloadObservations(
    val receivedAtMillis: Long,
    val worker: ObservedWorker,
    val savedEpisodes: Long? = null,
    val observedSeries: Long? = null,
    val activityAgeSeconds: Long? = null,
    val listsChecked: Long? = null,
    val listsTotal: Long? = null,
    val currentList: String? = null,
    val retrySeconds: Long? = null,
    val retryReason: String? = null,
    /** Why checked episodes were not downloaded: a count for every reason, in [NOT_DOWNLOADED] order. */
    val notDownloaded: Map<String, Long>? = null,
) {
    companion object {
        fun parse(envelope: JSONObject, receivedAtMillis: Long): DownloadObservations? {
            if (envelope.opt("ok") != true) return null
            val result = envelope.optJSONObject("result") ?: return null
            val worker = result.optJSONObject("worker") ?: return null
            val account = result.optJSONObject("account") ?: return null
            if (account.optString("status") !in setOf("held", "stopped", "finished", "running") &&
                account.opt("configured") != false) return null
            val running = worker.opt("running") as? Boolean ?: return null
            val state = when {
                !running -> ObservedWorker.OFF
                worker.optBoolean("stop_requested") -> ObservedWorker.STOPPING
                worker.optString("state") == "busy" -> ObservedWorker.WORKING
                worker.optString("state") == "ready" -> ObservedWorker.READY
                else -> ObservedWorker.AVAILABLE
            }
            val counts = result.optJSONObject("counts")
            val progress = result.optJSONObject("progress")
            val lists = account.optJSONObject("lists")?.takeIf { account.optString("phase") == "lists" }
            val total = count(lists, "total")?.takeIf { it > 0 }
            val checked = count(lists, "checked")?.takeIf { total != null && it <= total }
            val current = when (lists?.optString("current")) {
                "unlocked" -> say("downloads.bought")
                "subscribed" -> say("downloads.subscribed")
                "updated" -> say("downloads.updated")
                "recent" -> say("downloads.recent")
                "public_catalog" -> say("downloads.public_catalog")
                "free_episodes" -> say("downloads.free_episodes")
                "wait_until_free" -> say("downloads.wait_until_free")
                else -> null
            }
            val retry = account.optJSONObject("retry")?.takeIf { account.optString("status") == "running" }
            return DownloadObservations(receivedAtMillis, state, count(counts, "saved_episodes"),
                count(counts, "observed_series"), count(progress, "age_seconds"), checked,
                total.takeIf { checked != null }, current, count(retry, "seconds"),
                retry?.optString("reason")?.takeIf { it in setOf("source", "images", "connection", "idle") },
                notDownloaded(counts?.optJSONObject("not_downloaded")))
        }

        /** The reasons Settings lists, in its order. All must be counted, or none is shown. */
        val NOT_DOWNLOADED = listOf("locked", "scheduled", "temporary_access", "novel", "unsupported", "failed")

        private fun notDownloaded(value: JSONObject?): Map<String, Long>? {
            if (value == null || value.length() != NOT_DOWNLOADED.size) return null
            return NOT_DOWNLOADED.associateWith { count(value, it) ?: return null }
        }

        private fun count(value: JSONObject?, key: String): Long? = when (val raw = value?.opt(key)) {
            is Int -> raw.toLong().takeIf { it >= 0 }
            is Long -> raw.takeIf { it >= 0 }
            else -> null
        }
    }
}

enum class ObservedWorker(val label: String) {
    OFF(say("downloads.off")), STOPPING(say("downloads.stopping")), WORKING(say("downloads.working")), READY(say("downloads.ready")), AVAILABLE(say("downloads.available"))
}
