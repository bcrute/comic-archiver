package io.github.bcrute.comicarchiver.ui

import androidx.compose.foundation.clickable
import androidx.compose.material.icons.Icons
import androidx.compose.material.icons.filled.KeyboardArrowDown
import androidx.compose.material.icons.filled.KeyboardArrowUp
import androidx.compose.material3.Icon
import androidx.compose.ui.Alignment
import androidx.compose.foundation.layout.WindowInsets
import androidx.compose.foundation.layout.ime
import androidx.compose.ui.platform.LocalDensity
import androidx.compose.foundation.layout.Arrangement
import androidx.compose.foundation.layout.Column
import androidx.compose.foundation.layout.Row
import androidx.compose.foundation.layout.fillMaxSize
import androidx.compose.foundation.layout.fillMaxWidth
import androidx.compose.foundation.layout.heightIn
import androidx.compose.foundation.layout.padding
import androidx.compose.foundation.lazy.LazyColumn
import androidx.compose.foundation.lazy.LazyListScope
import androidx.compose.material3.MaterialTheme
import androidx.compose.material3.TriStateCheckbox
import androidx.compose.ui.state.ToggleableState
import androidx.compose.foundation.selection.triStateToggleable
import androidx.compose.material3.OutlinedButton
import androidx.compose.material3.Text
import androidx.compose.material3.TextButton
import androidx.compose.runtime.Composable
import androidx.compose.runtime.LaunchedEffect
import androidx.compose.ui.Modifier
import androidx.compose.ui.platform.testTag
import androidx.compose.ui.semantics.Role
import androidx.compose.ui.semantics.semantics
import androidx.compose.ui.semantics.stateDescription
import androidx.compose.ui.semantics.contentDescription
import androidx.compose.ui.text.style.TextOverflow
import androidx.compose.ui.unit.dp
import io.github.bcrute.comicarchiver.controller.EpisodeList
import io.github.bcrute.comicarchiver.controller.SiteChoice
import io.github.bcrute.comicarchiver.words.say

/**
 * The desktop's Library page: recorded episodes by site, series and episode, each with its
 * status, format and access. A list is read only when its site or series is opened, and
 * only the library's own record is read: no saved file is opened or checked.
 */
@Composable
fun EpisodeLibraryScreen(sites: List<SiteChoice>, lists: Map<String, EpisodeList>,
                         onLoad: (String, String?) -> Unit, onRefresh: () -> Unit,
                         onChooseComics: (Boolean, String?, String?, String?) -> Unit = { _, _, _, _ -> },
                         changing: Boolean = false, notice: String? = null, requestedProvider: String? = null, bulkChoices: Map<String, String> = emptyMap(),
                         leftOut: Map<String, String> = emptyMap(), onRequestConsumed: () -> Unit = {},
                         session: SeriesSession = androidx.compose.runtime.remember { SeriesSession() },
                         onSearch: (String, String, Boolean) -> Unit = { _, _, _ -> },
                         listStatus: Map<String, String> = emptyMap()) {
    // Places opened on screen, by the same key as their lists.
    val opened = session.opened
    val scroll = session.scroll
    val criteria = session.criteria
    val providers = sites.filter { it.enabled }.map { it.key }
    val pages = providers.mapNotNull { lists[it] }
    val count = when {
        pages.any { it.failed } -> say("library.could_not_read_retry")
        pages.size != providers.size || pages.any { !it.loaded || it.matched == null } -> say("library.loading")
        else -> say("library.of_series", "size" to pages.sumOf { it.matched ?: 0 }, "size2" to pages.sumOf { it.eligible ?: 0 })
    }
    LaunchedEffect(providers, changing, lists.isEmpty()) {
        if (!changing) onSearch(criteria.query, criteria.initial, criteria.descending)
    }
    LaunchedEffect(session.restore, lists, changing) {
        val place = session.restore ?: return@LaunchedEffect
        if (changing || opened.any { lists[it] == null || lists[it]?.loading == true }) return@LaunchedEffect
        val anchor = place.key as? String
        val keys = mutableListOf("heading")
        for (site in providers) {
            keys.add(site)
            if (site !in opened) continue
            if (!leftOut[site].isNullOrBlank()) keys.add("$site/left-out")
            val series = lists[site] ?: continue
            for (row in series.rows) {
                val key = EpisodeList.key(site, row.id)
                keys.add(key)
                if (key !in opened) continue
                val episodes = lists[key] ?: continue
                episodes.rows.forEach { keys.add("$key/${it.id}") }
                if (episodes.nextOffset != null) {
                    keys.add("$key/more")
                    if (anchor?.startsWith("$key/") == true && anchor !in keys && !episodes.failed) {
                        onLoad(site, row.id)
                        return@LaunchedEffect
                    }
                }
            }
            if (series.nextOffset != null) {
                keys.add("$site/more")
                if (anchor?.startsWith("$site/") == true && anchor !in keys && !series.failed) {
                    onLoad(site, null)
                    return@LaunchedEffect
                }
            }
        }
        val at = keys.indexOf(anchor)
        scroll.scrollToItem(at.coerceAtLeast(0), if (at >= 0) place.offset else 0)
        session.restore = null
    }
    LaunchedEffect(requestedProvider) {
        if (requestedProvider != null) {
            session.opened = listOf(requestedProvider)
            scroll.scrollToItem(0)
            onRequestConsumed()
        }
    }
    LaunchedEffect(opened, lists, changing, sites) {
        if (!changing) opened.filter { lists[it]?.let { value -> !value.loaded && !value.loading && !value.failed } != false }.forEach { key ->
            val parts = key.split('/', limit = 2)
            onLoad(parts[0], parts.getOrNull(1))
        }
    }
    fun toggle(site: String, seriesId: String?) {
        if (changing) return
        val key = EpisodeList.key(site, seriesId)
        if (key in opened) session.opened = opened - key
        else {
            session.opened = opened + key
            // Opening reads the list, and reads it again after a failure, as on the desktop.
            if (lists[key]?.loaded != true) onLoad(site, seriesId)
        }
    }
    Column(Modifier.fillMaxSize()) {
        SeriesSearch(criteria, count, false, scroll, enabled = !changing) { next ->
            session.change(next, providers)
            onSearch(next.query, next.initial, next.descending)
        }
        val typing = criteria.active && WindowInsets.ime.getBottom(LocalDensity.current) > 0
        LazyColumn(Modifier.weight(1f).padding(horizontal = 16.dp).testTag("episode-library-list"),
            state = scroll, verticalArrangement = Arrangement.spacedBy(4.dp)) {
            item(key = "heading") {
                // Keep the first match above the keyboard. Back restores the full toolbar.
                if (typing) {
                    Text(say("library.bulk_filtered"), style = MaterialTheme.typography.bodySmall)
                    return@item
                }
                Column(verticalArrangement = Arrangement.spacedBy(4.dp)) {
                    Row(Modifier.fillMaxWidth(), horizontalArrangement = Arrangement.spacedBy(8.dp)) {
                        // What this view is for, in its heading: it lists the whole account, not what is saved.
                        Text(say("library.choose_what_to_download"), Modifier.weight(1f), style = MaterialTheme.typography.headlineSmall)
                        OutlinedButton(onClick = onRefresh, enabled = !changing) { Text(say("library.refresh")) }
                    }
                    if (criteria.active) {
                        Text(say("library.bulk_filtered"), style = MaterialTheme.typography.bodySmall)
                    } else {
                        val policies = sites.filter { it.enabled }.map { site ->
                            val policy = bulkChoices[site.key]
                            if (!policy.isNullOrEmpty()) policy else lists[site.key]?.takeIf { it.loaded && it.nextOffset == null && !it.failed }?.let {
                                if (it.selectionExceptions.isNotEmpty() || it.rows.any { row -> row.mixed }) "mixed"
                                else if (it.selectionDefault) "on" else "off"
                            }
                        }
                        val ready = policies.isNotEmpty() && policies.none { it == null }
                        val all = ready && policies.all { it == "on" }
                        val none = ready && policies.all { it == "off" }
                        val bulk = if (all) ToggleableState.On else if (none) ToggleableState.Off else ToggleableState.Indeterminate
                        Row(Modifier.heightIn(min = 48.dp).testTag("comics-toggle-all").triStateToggleable(bulk, enabled = ready && !changing,
                            role = Role.Checkbox, onClick = { onChooseComics(!all, null, null, null) }),
                            horizontalArrangement = Arrangement.spacedBy(8.dp),
                            verticalAlignment = androidx.compose.ui.Alignment.CenterVertically) {
                            TriStateCheckbox(state = bulk, onClick = null)
                            Text(if (all) say("library.uncheck_all") else say("library.check_all"))
                        }
                        Text(say("library.check_a_series_or_episode_to"), style = MaterialTheme.typography.bodySmall)
                    }
                    if (notice != null) Text(notice, style = MaterialTheme.typography.bodySmall,
                        modifier = Modifier.testTag("comic-selection-notice"))
                    if (!criteria.active) Text(say("library.tap_a_series_to_see_its_episodes"), style = MaterialTheme.typography.bodySmall)
                    if (!criteria.active) Text(say("library.saved_can_include_cloud_storage_this"),
                        style = MaterialTheme.typography.bodySmall)
                }
            }
            sites.filter { it.enabled }.forEach { site ->
                val siteKey = EpisodeList.key(site.key)
                val series = lists[siteKey]
                val siteOpen = siteKey in opened
                item(key = siteKey) {
                    val status = if (series?.matched == 0 && (series.eligible ?: 0) > 0 && !series.failed)
                        say("library.no_matches") else placeStatus(series, say("library.expand_to_view"), say("library.recorded_list"))
                    EpisodeLine(site.name, status, listStatus[siteKey]?.takeIf { it.isNotBlank() }, 0, siteOpen,
                        "episodes-$siteKey", enabled = !changing, onToggle = { toggle(site.key, null) })
                }
                if (!siteOpen || series == null) return@forEach
                // Series out of view are named where they would be listed, so that they are not taken for lost.
                leftOut[site.key]?.takeIf { it.isNotBlank() }?.let { note ->
                    item(key = "$siteKey/left-out") {
                        Text(note, Modifier.fillMaxWidth().padding(start = 16.dp, top = 4.dp, bottom = 8.dp)
                            .testTag("episodes-left-out-$siteKey"), style = MaterialTheme.typography.bodySmall)
                    }
                }
                series.rows.forEach { row ->
                    val seriesKey = EpisodeList.key(site.key, row.id)
                    val episodes = lists[seriesKey]
                    val seriesOpen = seriesKey in opened
                    item(key = seriesKey) {
                        // A series whose episodes are not read yet has no format or access to say: say nothing of them.
                        val unknown = say("library.unknown")
                        EpisodeLine(row.title, placeStatus(episodes, row.status, row.status),
                            "${row.format} · ${row.access}".takeIf { row.format != unknown || row.access != unknown },
                            1, seriesOpen, "episodes-$seriesKey", onToggle = { toggle(site.key, row.id) },
                            selected = row.selected, mixed = row.mixed, enabled = !changing,
                            onSelected = { onChooseComics(it, site.key, row.id, null) })
                    }
                    if (!seriesOpen || episodes == null) return@forEach
                    episodes.rows.forEach { episode ->
                        item(key = "$seriesKey/${episode.id}") {
                            EpisodeLine(episode.title, episode.status, "${episode.format} · ${episode.access}", 2, null,
                                "episode-$seriesKey/${episode.id}", null, selected = episode.selected, enabled = !changing,
                                onSelected = { onChooseComics(it, site.key, row.id, episode.id) })
                        }
                    }
                    more(episodes, "$seriesKey/more", say("library.more_episodes"), 2) { onLoad(site.key, row.id) }
                }
                more(series, "$siteKey/more", say("library.more_series"), 1) { onLoad(site.key, null) }
            }
        }
    }
}

/** The desktop's second column for a site or a series: what it says before, while and after its list is read. */
private fun placeStatus(list: EpisodeList?, unread: String, read: String): String = when {
    list?.loading == true -> say("library.loading")
    list?.failed == true -> say("library.could_not_read_retry")
    list?.loaded != true -> unread
    list.rows.isEmpty() -> list.empty.ifBlank { read }
    else -> read
}

private fun LazyListScope.more(list: EpisodeList, key: String, label: String, depth: Int, onMore: () -> Unit) {
    if (list.nextOffset == null) return
    item(key = key) {
        TextButton(onClick = onMore, enabled = !list.loading,
            modifier = Modifier.padding(start = (16 * depth).dp).testTag(key)) {
            Text(if (list.loading) say("library.loading") else if (list.failed) say("library.could_not_read_retry") else label)
        }
    }
}

/** One line of the tree. A site or a series opens and closes; an episode only says what is recorded. */
@Composable
private fun EpisodeLine(title: String, status: String, detail: String?, depth: Int, open: Boolean?, tag: String,
                        onToggle: (() -> Unit)?, selected: Boolean? = null, mixed: Boolean = false, enabled: Boolean = true,
                        onSelected: (Boolean) -> Unit = {}) {
    val place = if (onToggle == null) Modifier else Modifier
        .clickable(enabled = enabled, role = Role.Button, onClick = onToggle)
        .semantics { stateDescription = if (open == true) say("library.expanded") else say("library.collapsed") }
    Row(Modifier.fillMaxWidth().then(place).padding(start = (16 * depth).dp, top = 8.dp, bottom = 8.dp).testTag(tag),
        horizontalArrangement = Arrangement.spacedBy(8.dp), verticalAlignment = Alignment.CenterVertically) {
        if (selected != null) TriStateCheckbox(state = if (mixed) ToggleableState.Indeterminate else ToggleableState(selected),
            onClick = { onSelected(mixed || !selected) }, enabled = enabled,
            modifier = Modifier.testTag("select-$tag").semantics { contentDescription = say("library.download_title", "title" to title) })
        Column(Modifier.weight(1f)) {
            Text(title, maxLines = 2, overflow = TextOverflow.Ellipsis,
                style = if (depth == 0) MaterialTheme.typography.titleMedium else MaterialTheme.typography.bodyLarge)
            if (detail != null) Text(detail, style = MaterialTheme.typography.bodySmall)
        }
        Text(status, style = MaterialTheme.typography.bodyMedium)
        // The same arrow as a Series card's: the row says "Expanded" or "Collapsed" itself, so this is for the eye only.
        if (open != null) Icon(if (open) Icons.Default.KeyboardArrowUp else Icons.Default.KeyboardArrowDown, contentDescription = null,
            modifier = Modifier.testTag(if (open) "episodes-arrow-up" else "episodes-arrow-down"))
    }
}
