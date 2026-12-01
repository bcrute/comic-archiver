package io.github.bcrute.comicarchiver.ui

import androidx.compose.foundation.clickable
import androidx.compose.material.icons.Icons
import androidx.compose.material.icons.filled.KeyboardArrowDown
import androidx.compose.material.icons.filled.KeyboardArrowUp
import androidx.compose.material3.Icon
import androidx.compose.ui.Alignment
import androidx.compose.foundation.layout.Arrangement
import androidx.compose.foundation.layout.Column
import androidx.compose.foundation.layout.Row
import androidx.compose.foundation.layout.fillMaxSize
import androidx.compose.foundation.layout.fillMaxWidth
import androidx.compose.foundation.layout.heightIn
import androidx.compose.foundation.layout.padding
import androidx.compose.foundation.lazy.LazyColumn
import androidx.compose.foundation.lazy.rememberLazyListState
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
import androidx.compose.runtime.getValue
import androidx.compose.runtime.mutableStateOf
import androidx.compose.runtime.saveable.rememberSaveable
import androidx.compose.runtime.setValue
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
                         leftOut: Map<String, String> = emptyMap(), onRequestConsumed: () -> Unit = {}) {
    // Places opened on screen, by the same key as their lists.
    var opened by rememberSaveable { mutableStateOf(listOf<String>()) }
    val scroll = rememberLazyListState()
    LaunchedEffect(requestedProvider) {
        if (requestedProvider != null) {
            opened = listOf(requestedProvider)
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
        if (key in opened) opened = opened - key
        else {
            opened = opened + key
            // Opening reads the list, and reads it again after a failure, as on the desktop.
            if (lists[key]?.loaded != true) onLoad(site, seriesId)
        }
    }
    LazyColumn(Modifier.fillMaxSize().padding(horizontal = 16.dp).testTag("episode-library-list"),
        state = scroll, verticalArrangement = Arrangement.spacedBy(4.dp)) {
        item(key = "heading") {
            Column(verticalArrangement = Arrangement.spacedBy(4.dp)) {
                Row(Modifier.fillMaxWidth(), horizontalArrangement = Arrangement.spacedBy(8.dp)) {
                    // What this view is for, in its heading: it lists the whole account, not what is saved.
                    Text(say("library.choose_what_to_download"), Modifier.weight(1f), style = MaterialTheme.typography.headlineSmall)
                    OutlinedButton(onClick = onRefresh, enabled = !changing) { Text(say("library.refresh")) }
                }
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
                if (notice != null) Text(notice, style = MaterialTheme.typography.bodySmall,
                    modifier = Modifier.testTag("comic-selection-notice"))
                Text(say("library.tap_a_series_to_see_its_episodes"), style = MaterialTheme.typography.bodySmall)
                Text(say("library.saved_can_include_cloud_storage_this"),
                    style = MaterialTheme.typography.bodySmall)
            }
        }
        sites.filter { it.enabled }.forEach { site ->
            val siteKey = EpisodeList.key(site.key)
            val series = lists[siteKey]
            val siteOpen = siteKey in opened
            item(key = siteKey) {
                EpisodeLine(site.name, placeStatus(series, say("library.expand_to_view"), say("library.recorded_list")), null, 0, siteOpen,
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
