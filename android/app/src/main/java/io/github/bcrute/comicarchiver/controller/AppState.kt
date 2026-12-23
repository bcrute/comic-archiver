package io.github.bcrute.comicarchiver.controller

import io.github.bcrute.comicarchiver.words.say

/** Frozen beta DTOs. The UI renders these; it never owns policy. */

data class AppState(
    val site: String,
    val signIn: SignInState,
    val download: DownloadState,
    val library: List<LibraryEntry>,
    val notice: Notice?,
    val settings: DownloadSettings? = null,
    val settingsBusy: Boolean = false,
    val settingsNotice: Notice? = null,
    val catalog: CatalogState = CatalogState(),
    /** The saved files of each series opened in the Library, by the series' folder. */
    val seriesFiles: Map<String, SeriesFiles> = emptyMap(),
    val theme: AppTheme = AppTheme.SYSTEM,
    val cloud: CloudStatus? = null,
    val cloudBusy: Boolean = false,
    val cloudNotice: Notice? = null,
    val sites: List<SiteChoice> = emptyList(),
    /** The Library's recorded episodes, by [EpisodeList.key]; read only as each site or series is opened. */
    val episodes: Map<String, EpisodeList> = emptyMap(),
    /** What Copy details or Save log for support last answered, and whether one is being made. */
    val supportNote: SupportNote? = null,
    val supportBusy: Boolean = false,
    val siteBusy: Boolean = false,
    val signInOrigin: String? = null,
    val signOutPending: Boolean = false,
    val libraryId: String = "default",
    val libraryBusy: Boolean = false,
    val workspaceReady: Boolean = true,
    val observations: DownloadObservations? = null,
    val statusReadFailed: Boolean = false,
    val admittedAtMillis: Long? = null,
    val cloudCheckedAtMillis: Long? = null,
    val cloudReadFailed: Boolean = false,
    /** Start all is going from site to site; the screens wait for it. */
    val startingAll: Boolean = false,
    val allSites: AllSites? = null,
    /** Each opened site's card, worded by the same model as the desktop's. */
    val siteCards: List<SiteCard> = emptyList(),
    val comicChoicesNotice: String? = null,
) {
    val downloadActive get() = download is DownloadState.Planning || download is DownloadState.Running
}

/** The line under the support buttons: the desktop's own words, and whether it reports a failure. */
data class SupportNote(val text: String, val failed: Boolean = false)

/** The desktop's words for its two support buttons, and the phone's for a copy that failed. */
object SupportWords {
    val ADDRESS get() = say("support.address")
    val EMAIL_OPENED get() = say("support.email_opened_with_the_log")
    val LOG_NOT_SAVED get() = say("support.log_not_saved_email_anyway")
    fun noEmailApp(name: String) = say("support.no_email_app_log_saved", "name" to name, "address" to ADDRESS)
    val NOTHING_WORKED get() = say("support.no_email_app_and_no_log", "address" to ADDRESS)
}

/** Saved-file counts over every site of the working library, and the sites they cover. */
data class AllSites(val sites: List<String>, val episodes: Long, val files: Long)

/** One site's card as the desktop would show it: its state in a word, its title and its rows. */
data class SiteCard(val site: String, val name: String, val title: String, val state: String,
                    val appearance: String, val message: String, val rows: List<CardRow>,
                    /** What Settings lists for the site: its download issues, and saved and pending by episode type. */
                    val issues: List<IssueCount> = emptyList(), val types: List<TypeCount> = emptyList(),
                    /** The download's own word for where it was when the card was read: running, stopped, finished. */
                    val download: String = "",
                    /** The card as the desktop draws it: its pill, its status line, its one button, Sign out, speed and episode types. */
                    val pill: String = state, val tone: String = "", val status: String = "", val statusError: Boolean = false,
                    val action: String = "", val actionText: String = "", val actionEnabled: Boolean = false,
                    val signOut: Boolean = false, val signOutEnabled: Boolean = false,
                    val speed: String = "", val speedEnabled: Boolean = false, val speeds: List<SpeedOption> = emptyList(),
                    val selection: String = "", val listOnly: Boolean = false, val hasEpisodes: Boolean = false, val hasList: Boolean = false, val bulk: String = "",
                    /** Which series the site downloads, in words; blank when the card has nothing to say of it. */
                    val chosen: String = "",
                    /** Which of the site's series are out of view, in words; blank when none is. */
                    val leftOut: String = "", val work: CardWork? = null, val selectionNote: String = "",
                    val details: String = "", val canRetryHistory: Boolean = false, val unsupportedOffset: Int? = null) {
    /** Whether the Library's lists read while [before] was this site's card are out of date now: episodes or a
     *  list have appeared (a cleared list shown again may bring only its series), a list-only fetch has stopped,
     *  or series have gone out of view or come back. */
    fun outdatesLists(before: SiteCard): Boolean = before.site == site && (hasEpisodes && !before.hasEpisodes ||
        hasList && !before.hasList || before.listOnly && before.download == "running" && download == "stopped" ||
        leftOut != before.leftOut)

    companion object {
        /** The cards of a site_cards answer, or null when it is not one. A card missing a part is left out. */
        fun parse(envelope: org.json.JSONObject): List<SiteCard>? {
            if (envelope.opt("ok") != true) return null
            val cards = envelope.optJSONObject("result")?.optJSONArray("cards") ?: return null
            return (0 until cards.length()).mapNotNull { index ->
                val card = cards.optJSONObject(index) ?: return@mapNotNull null
                val rows = card.optJSONArray("rows") ?: return@mapNotNull null
                val words = listOf("site", "name", "title", "state", "appearance").map { card.opt(it) as? String ?: return@mapNotNull null }
                SiteCard(words[0], words[1], words[2], words[3], words[4], card.opt("message") as? String ?: "",
                    (0 until rows.length()).map { at ->
                        val row = rows.optJSONObject(at) ?: return@mapNotNull null
                        CardRow(row.opt("name") as? String ?: return@mapNotNull null,
                            row.opt("value") as? String ?: return@mapNotNull null, row.opt("warning") == true)
                    },
                    (card.optJSONArray("issues") ?: org.json.JSONArray()).let { issues ->
                        (0 until issues.length()).map { at ->
                            val issue = issues.optJSONObject(at) ?: return@mapNotNull null
                            IssueCount(issue.opt("reason") as? String ?: return@mapNotNull null,
                                issue.opt("count") as? String ?: return@mapNotNull null)
                        }
                    },
                    (card.optJSONArray("types") ?: org.json.JSONArray()).let { types ->
                        (0 until types.length()).map { at ->
                            val type = types.optJSONObject(at) ?: return@mapNotNull null
                            TypeCount(type.opt("label") as? String ?: return@mapNotNull null,
                                type.opt("saved") as? String ?: return@mapNotNull null,
                                type.opt("waiting") as? String ?: return@mapNotNull null)
                        }
                    },
                    card.opt("download") as? String ?: "",
                    card.opt("pill") as? String ?: words[3], card.opt("tone") as? String ?: "",
                    card.opt("status") as? String ?: "", card.opt("status_error") == true,
                    card.opt("action") as? String ?: "", card.opt("action_text") as? String ?: "",
                    card.opt("action_enabled") == true, card.opt("signout") == true, card.opt("signout_enabled") == true,
                    card.opt("speed") as? String ?: "", card.opt("speed_enabled") == true,
                    (card.optJSONArray("speeds") ?: org.json.JSONArray()).let { speeds ->
                        (0 until speeds.length()).map { at ->
                            val speed = speeds.optJSONObject(at) ?: return@mapNotNull null
                            SpeedOption(speed.opt("key") as? String ?: return@mapNotNull null,
                                speed.opt("label") as? String ?: return@mapNotNull null)
                        }
                    },
                    card.opt("selection") as? String ?: "", card.optBoolean("list_only"), card.optBoolean("has_episodes"), card.optBoolean("has_list"), card.optString("bulk"), card.opt("chosen") as? String ?: "",
                    card.opt("left_out") as? String ?: "", card.optJSONObject("work")?.let {
                        CardWork(it.optString("check"), it.optString("check_time"), it.optString("save"),
                            it.optString("save_time"), it.optString("space"), it.optBoolean("short"))
                    }, card.optString("selection_note"), card.optString("details"), card.optBoolean("can_retry_history"),
                    card.opt("unsupported_next_offset") as? Int)
            }
        }
    }
}

data class CardWork(val check: String, val checkTime: String, val save: String, val saveTime: String,
                    val space: String, val short: Boolean)

data class CardRow(val name: String, val value: String, val warning: Boolean)

/** One of a site's download speeds, in the desktop's words. */
data class SpeedOption(val key: String, val label: String)

/** One line of the Library's recorded episodes, in the desktop's words: a series under its site, or an episode under its series. */
data class EpisodeRow(val id: String, val title: String, val status: String, val format: String, val access: String,
                      val selected: Boolean? = null, val mixed: Boolean = false)

data class IssueTitlePage(val titles: List<String>, val nextOffset: Int?)

/** What has been read under one site, or under one of its series. */
data class EpisodeList(
    val rows: List<EpisodeRow> = emptyList(),
    /** Where the next page starts; null when everything is listed. */
    val nextOffset: Int? = null,
    val loading: Boolean = false,
    val failed: Boolean = false,
    val loaded: Boolean = false,
    /** What to say when nothing is listed. */
    val empty: String = "",
    val selectionDefault: Boolean = true,
    val selectionExceptions: Set<String> = emptySet(),
    val matched: Int? = null,
    val eligible: Int? = null,
) {
    companion object {
        /** The place of a site's series list, or of one series' episode list. */
        fun key(site: String, seriesId: String? = null): String = if (seriesId == null) site else "$site/$seriesId"

        /** One page of an episode_inventory answer added to what was read before, or null when it is not one. */
        fun parse(envelope: org.json.JSONObject, before: EpisodeList): EpisodeList? {
            if (envelope.opt("ok") != true) return null
            val result = envelope.optJSONObject("result") ?: return null
            val items = result.optJSONArray("items") ?: return null
            val next = when (val value = result.opt("next_offset")) {
                null, org.json.JSONObject.NULL -> null
                is Int -> value.takeIf { it > (before.nextOffset ?: 0) } ?: return null
                else -> return null
            }
            val rows = (0 until items.length()).map { index ->
                val item = items.optJSONObject(index) ?: return null
                val words = listOf("id", "title", "status", "format", "access").map { item.opt(it) as? String ?: return null }
                if (words[0].isBlank()) return null
                val chosen = when (val value = item.opt("selected")) {
                    null, org.json.JSONObject.NULL -> null
                    is Boolean -> value
                    else -> return null
                }
                EpisodeRow(words[0], words[1], words[2], words[3], words[4], chosen, item.opt("mixed") == true)
            }
            val policy = result.optJSONObject("comic_selection")
            val default = if (policy == null) true else policy.opt("default") as? Boolean ?: return null
            val exceptions = if (policy == null) emptySet() else {
                val entries = policy.optJSONArray("exceptions") ?: return null
                (0 until entries.length()).map { entries.opt(it) as? String ?: return null }.toSet()
            }
            val known = before.rows.map { it.id }.toSet()
            val matched = result.opt("matched") as? Int
            val eligible = result.opt("eligible") as? Int
            if (result.has("matched") || result.has("eligible")) {
                if (matched == null || eligible == null || matched !in 0..eligible ||
                    (before.loaded && (matched != before.matched || eligible != before.eligible))) return null
            }
            return EpisodeList(before.rows + rows.filter { it.id !in known }, next, loaded = true,
                empty = result.opt("empty") as? String ?: "", selectionDefault = default, selectionExceptions = exceptions,
                matched = matched, eligible = eligible)
        }
    }
}

/** A download issue and how many episodes have it, as the desktop's Settings lists them. */
data class IssueCount(val reason: String, val count: String)

/** An episode type with its saved and pending counts, already worded. */
data class TypeCount(val label: String, val saved: String, val waiting: String)

data class SiteChoice(val key: String, val name: String, val enabled: Boolean, val reason: String? = null,
                      val signInAvailable: Boolean = enabled,
                      /** This site is saving now, whichever site is being shown. */
                      val saving: Boolean = false)

enum class AppTheme(val label: String) { SYSTEM(say("app.system")), LIGHT(say("app.light")), DARK(say("app.dark")) }

data class SpeedChoice(val key: String, val label: String, val available: Boolean)

/** One of the site's episode types, in the desktop's words, and whether it is downloaded. */
data class DownloadTypeChoice(val key: String, val label: String, val help: String, val chosen: Boolean)

data class DownloadSettings(
    val wifiOnly: Boolean,
    val speed: String,
    val speeds: List<SpeedChoice>,
    val connection: String,
    val metered: Boolean?,
    val allowed: Boolean,
    val downloadTypes: List<DownloadTypeChoice> = emptyList(),
    /** What else the site saves beside each episode when chosen; empty for a site that shows none. */
    val downloadExtras: List<DownloadTypeChoice> = emptyList(),
    val thoroughOwnership: Boolean? = null,
)

sealed interface SignInState {
    data object SignedOut : SignInState

    /** Checking the saved WebView session without opening or navigating a sign-in page. */
    data object Restoring : SignInState

    /** The sign-in page currently shown; the URL is the site's own page. */
    data class Page(val url: String) : SignInState

    /** Waiting for the platform cookie store to settle after a step. */
    data object Settling : SignInState

    data class SignedIn(val site: String) : SignInState
    data class Failed(val code: String) : SignInState
}

sealed interface DownloadState {
    /**
     * The only state at cold start, after process death and after update; a plan the user
     * paused then reads as Paused. Every transition into Running requires the go() action;
     * nothing resumes on its own.
     */
    data object Held : DownloadState
    data object Planning : DownloadState
    data class Running(val done: Int, val total: Int, val description: String? = null,
                       val detail: String? = null) : DownloadState
    data class Paused(val reason: String) : DownloadState
    data class Finished(val summary: String) : DownloadState
    data class Failed(val code: String) : DownloadState
}

enum class LibraryKind { COMIC, NOVELS }

data class LibraryEntry(
    val seriesId: String,
    val title: String,
    val kind: LibraryKind,
    val episodeCount: Int,
    val savedCount: Int,
    /** The name of the series' folder in the library: what its files are asked for by. */
    val folder: String = seriesId,
)

/** User-visible words only: no paths, hosts, tokens or stack traces. */
data class Notice(val code: String, val message: String)

/** Public error and hold words (contract §7); each maps to one notice and one recovery action. */
object BetaCodes {
    const val LOGIN_REQUIRED = "login_required"
    const val METERED_HOLD = "metered_hold"
    const val CONNECTION_UNVERIFIED = "connection_unverified"
    const val STORAGE_LOW = "storage_low"
    const val SOURCE_REFUSED = "source_refused"
    const val JOB_FAILED = "job_failed"
    const val EXPORT_INTERRUPTED = "export_interrupted"
    const val WORKER_OFFLINE = "worker_offline"
    const val UNSUPPORTED_SITE = "unsupported_site"
}
