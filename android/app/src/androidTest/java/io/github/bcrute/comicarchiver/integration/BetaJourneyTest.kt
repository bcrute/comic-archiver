package io.github.bcrute.comicarchiver.integration

import android.net.Uri
import android.os.Bundle
import android.os.SystemClock
import android.provider.DocumentsContract
import android.provider.DocumentsContract.Document
import androidx.test.core.app.ActivityScenario
import androidx.test.core.app.ApplicationProvider
import androidx.test.ext.junit.runners.AndroidJUnit4
import androidx.test.platform.app.InstrumentationRegistry
import androidx.test.runner.lifecycle.ActivityLifecycleMonitorRegistry
import androidx.test.runner.lifecycle.Stage
import androidx.test.uiautomator.By
import androidx.test.uiautomator.BySelector
import androidx.test.uiautomator.Direction
import androidx.test.uiautomator.StaleObjectException
import androidx.test.uiautomator.UiObject2
import androidx.test.uiautomator.UiDevice
import androidx.test.uiautomator.Until
import androidx.core.content.FileProvider
import io.github.bcrute.comicarchiver.MainActivity
import io.github.bcrute.comicarchiver.controller.DownloadState
import io.github.bcrute.comicarchiver.controller.SignInState
import io.github.bcrute.comicarchiver.export.FileJournalStore
import io.github.bcrute.comicarchiver.export.ExportManifestParser
import io.github.bcrute.comicarchiver.export.FolderCopyPhase
import io.github.bcrute.comicarchiver.export.JournalState
import io.github.bcrute.comicarchiver.ui.ExportPhaseUi
import io.github.bcrute.comicarchiver.runtime.WorkingLibraryPhase
import org.json.JSONArray
import org.json.JSONObject
import org.junit.Assert.*
import org.junit.Test
import org.junit.runner.RunWith
import java.io.File
import java.security.MessageDigest
import java.util.concurrent.CountDownLatch
import java.util.concurrent.TimeUnit
import java.util.concurrent.atomic.AtomicReference
import java.util.regex.Pattern
import java.util.zip.CRC32
import java.util.zip.ZipFile

/** Two host-coordinated phases: the first is deliberately killed during a real provider write.
 * Only the second is expected to finish JUnit. Neither may run on the owner's dev phone. */
@RunWith(AndroidJUnit4::class)
class BetaJourneyTest {
    private val app get() = ApplicationProvider.getApplicationContext<BetaTestApplication>()
    private val device get() = UiDevice.getInstance(InstrumentationRegistry.getInstrumentation())
    private val control = Uri.parse("content://io.github.bcrute.comicarchiver.test.control")
    private val evidence get() = app.filesDir.resolve("integration-code")
    private fun observe() = JSONObject(app.fixture().callAttr("observation").toString())
    private fun documents(action: String = "status"): Bundle =
        requireNotNull(app.contentResolver.call(control, action, null, null))

    private fun await(label: String, timeout: Long = 90_000,
                      terminal: () -> Boolean = { false }, condition: () -> Boolean) {
        val deadline = SystemClock.elapsedRealtime() + timeout
        while (SystemClock.elapsedRealtime() < deadline) {
            if (condition()) return
            if (terminal()) failure("Stopped before $label")
            SystemClock.sleep(100)
        }
        failure("Timed out: $label")
    }
    private fun captureFailure(label: String) {
        // This Application refuses real devices/accounts. Keep the genuine
        // controller/worker/network observation before instrumentation exits.
        if (label == "refreshed partial Tapas card" || label.contains("incomplete Recent list")) {
            save("discovery-card.json", JSONObject(app.bridge.dispatch("site_cards", JSONObject()
                .put("base_root", app.workspace.base.absolutePath).put("shown", "tapas").put("signed_in", true).toString())))
        }
        save("timeout.json", JSONObject().put("waiting_for", label)
            .put("sign_in", app.controller.state.value.signIn.toString())
            .put("download", app.controller.state.value.download.toString())
            .put("settings", app.controller.state.value.settings.toString())
            .put("notice", app.controller.state.value.notice.toString())
            .put("observation", observe())
            .put("worker", JSONObject(app.bridge.dispatch("worker_status", JSONObject()
                .put("session_root", app.workspace.session.absolutePath).toString()))))
        device.takeScreenshot(evidence.resolve("timeout.png"))
        device.dumpWindowHierarchy(evidence.resolve("timeout-hierarchy.xml"))
    }
    private fun failure(label: String): Nothing {
        captureFailure(label)
        throw AssertionError(label)
    }
    private fun stage(name: String, details: JSONObject = JSONObject()) {
        save("checkpoint.json", details.put("phase", name).put("elapsed_ms", SystemClock.elapsedRealtime()))
    }
    private fun recreateObserved() {
        stage("recreating")
        val started = SystemClock.elapsedRealtime()
        val testThread = Thread.currentThread()
        val done = CountDownLatch(1)
        runCatching { app.fixture().callAttr("begin_recreation_watch") }
        val watcher = Thread({
            if (!done.await(15, TimeUnit.SECONDS)) runCatching {
                val rows = Thread.getAllStackTraces().entries.sortedBy { it.key.name }
                fun trace(row: Map.Entry<Thread, Array<StackTraceElement>>) =
                    row.key.name + " [" + row.key.state + "]\n" + row.value.joinToString("\n") + "\n\n"
                evidence.resolve("recreation-java.txt").writeText(rows.joinToString("") { trace(it) }.take(60_000))
                evidence.resolve("recreation-java-main.txt").writeText(rows.filter {
                    it.key.name == "main" || it.key === testThread
                }.joinToString("") { trace(it) }.take(12_000))
            }
        }, "fixture-recreation-watch").apply { isDaemon = true; start() }
        try {
            // ActivityScenario.recreate first waits indefinitely for UI idleness.
            // Exercise real framework recreation while saving is deliberately
            // active, then verify actual destruction and a new resumed instance.
            val instrumentation = InstrumentationRegistry.getInstrumentation()
            val previous = AtomicReference<MainActivity>()
            instrumentation.runOnMainSync {
                val current = ActivityLifecycleMonitorRegistry.getInstance()
                    .getActivitiesInStage(Stage.RESUMED).filterIsInstance<MainActivity>().single()
                previous.set(current)
                current.recreate()
            }
            await("native Activity destruction and resumed replacement", 30_000) {
                var replaced = false
                instrumentation.runOnMainSync {
                    val monitor = ActivityLifecycleMonitorRegistry.getInstance()
                    replaced = monitor.getLifecycleStageOf(previous.get()) == Stage.DESTROYED &&
                        monitor.getActivitiesInStage(Stage.RESUMED)
                            .filterIsInstance<MainActivity>().any { it !== previous.get() }
                }
                replaced
            }
        }
        finally {
            done.countDown()
            watcher.join(1_000)
            runCatching { app.fixture().callAttr("end_recreation_watch") }
        }
        stage("recreated", JSONObject().put("duration_ms", SystemClock.elapsedRealtime() - started))
    }
    private fun clickIfPresent(selector: BySelector, timeout: Long = 1_500,
                               before: (UiObject2) -> Unit = {}): Boolean {
        val deadline = SystemClock.elapsedRealtime() + timeout
        while (SystemClock.elapsedRealtime() < deadline) {
            try {
                val node = device.wait(Until.findObject(selector),
                    minOf(500L, maxOf(1L, deadline - SystemClock.elapsedRealtime()))) ?: continue
                assertTrue("Control disabled: $selector", node.isEnabled)
                before(node)
                node.click()
                return true
            } catch (_: StaleObjectException) {
                // DocumentsUI can replace a row between lookup and click.
                // Re-find that same selector, as the platform API requires;
                // do not retry a completed action or suppress other failures.
                SystemClock.sleep(100)
            }
        }
        return false
    }
    private fun nativeClick(selector: BySelector, label: String, timeout: Long = 15_000,
                            before: (UiObject2) -> Unit = {}) {
        if (!clickIfPresent(selector, timeout, before)) failure("Control not reachable: $label")
    }
    private fun click(text: String) {
        val destination = mapOf("Downloads" to "nav-saving", "Library" to "nav-library", "Settings" to "nav-settings",
            "Sign in to Tapas" to "card-action-tapas", "Start saving" to "card-action-tapas")[text]
        val selector = if (destination != null) By.res(destination) else By.text(text)
        click(selector, text)
    }
    private fun click(selector: BySelector, label: String, before: (UiObject2) -> Unit = {}) {
        repeat(8) {
            // Wait for Compose's accessibility publication before scrolling.
            // A label may be a non-clickable child: click its real bounds.
            if (clickIfPresent(selector, before = before)) return
            try {
                device.findObjects(By.scrollable(true)).maxByOrNull { it.visibleBounds.height() }
                    ?.scroll(Direction.DOWN, 0.7f)
            } catch (_: StaleObjectException) {
                // Re-query the current scroll container on the next iteration.
            }
        }
        nativeClick(selector, label, 1_500, before) // Include the final scroll's result.
    }
    private fun startSaving() {
        // The site's own card starts it, as on the desktop.
        click("Start saving")
    }
    private fun openLibraryOptions() {
        nativeClick(By.desc("Library options"), "Library options", 10_000)
    }
    private fun openExport() { openLibraryOptions(); click("Export files") }
    private fun openSetting(name: String) {
        click("Settings")
        // Settings reopens on the page it last showed; start again from its list.
        if (device.wait(Until.hasObject(By.text("All settings")), 1_500)) click("All settings")
        click(name)
    }
    private fun allowFixtureConnectionIfHeld() {
        await("native connection settings") { app.controller.state.value.settings != null }
        if (app.controller.state.value.settings?.allowed == false) {
            // An emulator's real default route may be metered/unknown. Exercise
            // the user's normal explicit opt-in, never falsify platform facts.
            openSetting("Download preferences")
            nativeClick(By.desc("Also save on metered and mobile connections"), "Metered connection opt-in", 10_000) {
                assertFalse(it.isChecked)
            }
            await("explicit metered connection choice") { app.controller.state.value.settings?.allowed == true }
            click("Downloads")
        }
    }
    private fun save(name: String, value: JSONObject) {
        value.put("run_token", FixtureSafety.runToken)
        evidence.mkdirs()
        val scratch = evidence.resolve("$name.tmp")
        scratch.writeText(value.toString())
        check(scratch.renameTo(evidence.resolve(name)))
    }
    private fun archives() = app.workspace.root.resolve("Library").walkTopDown()
        .filter { it.isFile && it.extension in setOf("cbz", "epub") }.sortedBy { it.path }.toList()
    private fun hash(bytes: ByteArray) = MessageDigest.getInstance("SHA-256").digest(bytes)
        .joinToString("") { "%02x".format(it) }
    private fun originals(root: File = app.workspace.root) = JSONArray(root.resolve("Library").walkTopDown()
        .filter { it.isFile && it.extension in setOf("cbz", "epub") }.sortedBy { it.path }.map { file -> JSONObject()
        .put("name", file.relativeTo(root).invariantSeparatorsPath)
        .put("bytes", file.length()).put("sha256", hash(file.readBytes())) }.toList())
    private fun sameOriginals(before: JSONArray) {
        val current = originals()
        assertEquals(before.toString(), current.toString())
    }
    private fun journal() = FileJournalStore(app.filesDir.resolve("export/journal-v1.txt")).load()
    private fun exportableCount(): Int {
        val manifest = ExportManifestParser.parse(app.bridge.dispatch("export_manifest",
            JSONObject().put("root", app.workspace.root.absolutePath).toString()))
        return if (manifest.refused || manifest.invalid != 0) -1 else manifest.entries.size
    }

    private fun verifyOutputs() {
        val files = archives()
        assertEquals(1, files.count { it.extension == "cbz" })
        assertEquals(1, files.count { it.extension == "epub" })
        assertTrue("Comic must exceed the provider pipe's capacity",
            files.single { it.extension == "cbz" }.length() > 1024 * 1024)
        val expected = observe().getJSONArray("page_hashes")
        ZipFile(files.single { it.extension == "cbz" }).use { zip ->
            val pages = zip.entries().asSequence().filter { it.name.endsWith(".png") }.toList()
            assertEquals(2, pages.size)
            pages.forEachIndexed { index, entry ->
                val bytes = zip.getInputStream(entry).use { it.readBytes() }
                assertEquals(expected.getString(index), hash(bytes))
                assertEquals(entry.crc, CRC32().apply { update(bytes) }.value)
            }
        }
        ZipFile(files.single { it.extension == "epub" }).use { zip ->
            assertEquals("application/epub+zip", zip.getInputStream(zip.getEntry("mimetype"))
                .bufferedReader().use { it.readText() })
            assertNotNull(zip.getEntry("META-INF/container.xml"))
            assertNotNull(zip.getEntry("EPUB/package.opf"))
            val chapter = zip.getInputStream(zip.getEntry("EPUB/chapter.xhtml")).bufferedReader().use { it.readText() }
            assertTrue(chapter.contains(observe().getString("novel_text")))
            assertFalse(chapter.contains("<script"))
        }
        val facts = observe()
        assertEquals(0, facts.getInt("asset_cookie_leaks"))
        assertEquals(0, facts.getInt("unexpected_requests"))
        assertFalse(facts.getBoolean("locked_reader_requested"))
        assertTrue(facts.getBoolean("browser_agent_seen"))
        assertEquals(2, facts.getJSONArray("subscribed_pages").length())
    }

    private fun openFixtureRoot() {
        val picker = By.pkg(Pattern.compile("com\\.(?:android|google\\.android)\\.documentsui"))
        await("system folder picker", 15_000) { device.hasObject(picker) }
        val title = "Archive integration fixture"
        if (!device.wait(Until.hasObject(By.text(title)), 1500)) {
            nativeClick(By.desc(Pattern.compile("(?i)(show roots|open navigation drawer|show navigation drawer)")),
                "System folder picker roots")
        }
        nativeClick(By.text(title), "Fixture root in system picker")
    }

    private fun pickTree() {
        documents() // Start the independent fixture provider before the picker queries roots.
        openExport()
        click("Choose export folder")
        openFixtureRoot()
        nativeClick(By.text(Pattern.compile("(?i)(use this folder|select)")), "Use this export folder")
        clickIfPresent(By.text(Pattern.compile("(?i)allow")), 2_000)
        await("persisted fixture tree", 15_000) { app.exports.panel.value.phase == ExportPhaseUi.READY }
        val uri = app.getSharedPreferences("comicarchiver_export", 0).getString("tree_uri", null)
        assertEquals("io.github.bcrute.comicarchiver.test.documents", Uri.parse(requireNotNull(uri)).authority)
        assertTrue(app.contentResolver.persistedUriPermissions.any { it.uri.toString() == uri && it.isReadPermission && it.isWritePermission })
    }

    private fun enableComicsFolder(count: Int, fromLibrary: Boolean = false) {
        if (!fromLibrary) openSetting("Comics folder")
        click("Choose folder")
        documents()
        await("folder copy preview") { device.hasObject(By.textStartsWith("Local archives to copy: $count (")) }
        assertTrue(device.takeScreenshot(evidence.resolve("comics-folder-preview.png")))
        click("Continue to folder picker")
        openFixtureRoot()
        nativeClick(By.text(Pattern.compile("(?i)(use this folder|select)")), "Use this Comics folder")
        clickIfPresent(By.text(Pattern.compile("(?i)allow")), 2_000)
    }

    /** Real system picker -> read-only capture -> JNI/shared verifier -> held root switch, with test-owned data. */
    private fun verifyWorkingLibraryChange(stopped: DownloadState): JSONObject {
        val original = app.workspace
        val originalExportPhase = app.exports.panel.value.phase
        val originalFiles = originals()
        val binding = JSONObject(app.fixture().callAttr("working_library_facts", original.root.absolutePath).toString())
        assertEquals(2, binding.getInt("binding_fields"))
        val exportTree = Uri.parse(requireNotNull(app.getSharedPreferences("comicarchiver_export", 0).getString("tree_uri", null)))
        val destination = DocumentsContract.buildDocumentUriUsingTree(exportTree, DocumentsContract.getTreeDocumentId(exportTree))
        val made = mutableListOf<Uri>()
        val savedSource = mutableListOf<Pair<Uri, String>>()
        fun directory(parent: Uri, name: String) = requireNotNull(DocumentsContract.createDocument(
            app.contentResolver, parent, Document.MIME_TYPE_DIR, name)).also { made.add(it) }
        fun file(parent: Uri, name: String, bytes: ByteArray) {
            check(bytes.size <= 16 * 1024 * 1024)
            val document = requireNotNull(DocumentsContract.createDocument(app.contentResolver, parent, "application/octet-stream", name))
            made.add(document)
            requireNotNull(app.contentResolver.openOutputStream(document, "wt")).use { it.write(bytes) }
            savedSource.add(document to hash(bytes))
        }
        var newId: String? = null
        var imported: JSONArray? = null
        try {
            val source = directory(destination, "Integration working library")
            val library = directory(source, "Library")
            for (series in original.library.listFiles().orEmpty().filter { it.isDirectory && !it.name.startsWith('.') }) {
                val folder = directory(library, series.name)
                for (item in series.listFiles().orEmpty().filter { it.isFile }) file(folder, item.name, item.readBytes())
            }
            val state = directory(library, ".archive-state")
            for (name in listOf("inventory.sqlite3", "inventory.sqlite3-wal", "inventory.sqlite3-shm", "inventory.sqlite3-journal")) {
                val input = original.library.resolve(".archive-state/$name")
                if (input.isFile) file(state, name, input.readBytes())
            }
            val provenance = directory(state, "provenance")
            for (input in original.library.resolve(".archive-state/provenance").listFiles().orEmpty()) file(provenance, input.name, input.readBytes())
            file(directory(source, ".comic-session"), "import-secret.json", "SOURCE_COOKIE_MUST_STAY_HERE".toByteArray())
            file(directory(source, ".comic-automation"), "source-queue.json", "SOURCE_QUEUE_MUST_NOT_RUN".toByteArray())
            click("Switch library")
            await("working choices") { !app.workingLibraries.state.value.loading }
            click("Add library from folder")
            openFixtureRoot()
            nativeClick(By.text("Integration working library"), "Integration working library")
            nativeClick(By.text(Pattern.compile("(?i)(use this folder|select)")), "Use this working library folder")
            clickIfPresent(By.text(Pattern.compile("(?i)allow")), 2_000)
            await("working source preview", 30_000) { app.workingLibraries.state.value.phase == WorkingLibraryPhase.PREVIEW }
            assertEquals(original.libraryId, app.workspace.libraryId)
            assertTrue(device.wait(Until.hasObject(By.text("Use new library")), 10_000))
            assertTrue(device.takeScreenshot(evidence.resolve("library-import.png")))
            click("Use new library")
            await("verified working copy selected", 60_000) { app.workspace.libraryId != original.libraryId &&
                !app.controller.state.value.libraryBusy && app.workingLibraries.state.value.phase == WorkingLibraryPhase.IDLE }
            newId = app.workspace.libraryId
            val copiedArchives = originals()
            imported = copiedArchives
            fun digests(rows: JSONArray) = (0 until rows.length()).map { rows.getJSONObject(it).getString("sha256") }.sorted()
            assertEquals(digests(originalFiles), digests(copiedArchives))
            for (archive in archives()) {
                val uri = FileProvider.getUriForFile(app, app.packageName + ".archives", archive)
                assertEquals("managed-libraries", uri.pathSegments.first())
                assertEquals(newId, uri.pathSegments[1])
                assertEquals(hash(archive.readBytes()), requireNotNull(app.contentResolver.openInputStream(uri)).use { hash(it.readBytes()) })
            }
            val facts = JSONObject(app.fixture().callAttr("working_library_facts", app.workspace.root.absolutePath).toString())
            assertEquals(binding.getString("binding_digest"), facts.getString("binding_digest"))
            assertEquals(2, facts.getInt("binding_fields")); assertEquals(2, facts.getInt("archived")); assertEquals(0, facts.getInt("not_archived"))
            assertFalse(app.workspace.root.resolve(".comic-session/import-secret.json").exists())
            assertFalse(app.workspace.root.resolve(".comic-automation/source-queue.json").exists())
            assertEquals(ExportPhaseUi.NOT_PICKED, app.exports.panel.value.phase)
            assertEquals(DownloadState.Held, app.controller.state.value.download)
            // The source's session was excluded. The private profile must verify
            // the imported binding without opening a sign-in page or starting a download.
            allowFixtureConnectionIfHeld()
            await("existing account verified for imported library without sign-in", 30_000) {
                app.controller.state.value.signIn is SignInState.SignedIn
            }
            assertTrue(app.workspace.session.resolve("android.json").isFile)
            val verifiedBinding = JSONObject(app.fixture().callAttr("working_library_facts", app.workspace.root.absolutePath).toString())
            assertEquals(binding.getString("binding_digest"), verifiedBinding.getString("binding_digest"))
            assertEquals(DownloadState.Held, app.controller.state.value.download)
            assertEquals(0, observe().getInt("asset_requests"))
            assertEquals(originalFiles.toString(), originals(original.root).toString())
            savedSource.forEach { (uri, expected) ->
                val observed = requireNotNull(app.contentResolver.openInputStream(uri)).use { hash(it.readBytes()) }
                assertEquals(expected, observed)
            }
            openSetting("Manage libraries")
            assertTrue(device.wait(Until.hasObject(By.text("Active library: ${app.libraryLocations.current().label}")), 10_000))
            assertTrue(device.takeScreenshot(evidence.resolve("library-switch.png")))
            click(By.desc("Switch to This device"), "Switch to original library")
            await("original working library restored") { app.workspace.libraryId == original.libraryId && !app.controller.state.value.libraryBusy }
            await("original account restored without a new sign-in", 30_000) {
                app.controller.state.value.signIn is SignInState.SignedIn
            }
            assertEquals(originalFiles.toString(), originals().toString())
            assertEquals(originalExportPhase, app.exports.panel.value.phase)
            assertEquals(stopped, app.controller.state.value.download)
            assertEquals(0, observe().getInt("asset_requests"))
        } finally {
            // Explicit test teardown through the original writable fixture grant, after source-retention checks.
            made.asReversed().forEach { assertTrue(DocumentsContract.deleteDocument(app.contentResolver, it)) }
        }
        assertNotNull(newId); assertNotNull(imported)
        return JSONObject().put("working_library_adopted", true).put("library_binding_preserved", true)
            .put("library_originals_preserved", true).put("library_switch_held", true).put("managed_archive_grants", true)
            .put("adopted_library_id", newId).put("adopted_archives", imported)
    }

    /** Focused native discovery diagnostic; supplies no real-provider account evidence. */
    @Test fun nativeDiscoveryFollowsTheActualProvidedPagerAndFreeFilter() {
        FixtureSafety.requireEmulator()
        app.fixture().callAttr("enable_native_discovery_diagnostic")
        assertTrue("Required native WebView execution/profile features are unavailable", app.readingBrowser.available())
        ActivityScenario.launch(MainActivity::class.java).use {
            try {
                await("cold fixture startup") { !app.controller.state.value.siteBusy &&
                    app.controller.state.value.signIn == SignInState.SignedOut }
                click("Sign in to Tapas")
                nativeClick(By.text("Sign in to fixture"), "Fixture sign-in", 20_000)
                await("verified native fixture sign-in") { app.controller.state.value.signIn is SignInState.SignedIn }
                allowFixtureConnectionIfHeld()
                val free = mapOf("bought" to false, "free" to true, "limited" to false, "unclassified" to false)
                InstrumentationRegistry.getInstrumentation().runOnMainSync { app.controller.setDownloadTypes(free) }
                await("Free alone selected") {
                    !app.controller.state.value.settingsBusy &&
                        app.controller.state.value.settings?.downloadTypes?.associate { it.key to it.chosen } == free
                }
                InstrumentationRegistry.getInstrumentation().runOnMainSync { app.controller.listPreference("tapas", "list") }
                await("list-only discovery enabled") { !app.controller.state.value.settingsBusy &&
                    app.controller.state.value.siteCards.any { it.site == "tapas" && it.listOnly } }
                startSaving()
                await("native list observations", 150_000) {
                    val rows = observe().getJSONArray("native_library_diagnostics")
                    rows.length() >= 4 || (0 until rows.length()).any { !rows.getJSONObject(it).optBoolean("complete") }
                }
                val observations = observe().getJSONArray("native_library_diagnostics")
                for (category in listOf("subscribed", "updated", "recent", "free_episodes")) {
                    val rows = (0 until observations.length()).map { observations.getJSONObject(it) }
                        .filter { it.optString("category") == category }
                    assertEquals("Expected one actual $category result", 1, rows.size)
                    assertTrue("Incomplete native $category observation: ${rows.single()}",
                        rows.single().optBoolean("complete"))
                    assertEquals("Actual $category must navigate both supplied pages", 2,
                        rows.single().getJSONArray("pages").length())
                }
                await("catalog-only novel and mature comic listed", 150_000) {
                    app.fixture().callAttr("catalog_only_episodes", app.workspace.root.absolutePath).toInt() == 2
                }
                assertEquals(0, observe().getInt("asset_requests"))
            } finally {
                save("native-discovery-diagnostic.json", observe())
                InstrumentationRegistry.getInstrumentation().runOnMainSync { app.controller.pause() }
                app.fixture().callAttr("release_transfer")
            }
        }
    }

    @Test fun finishedRoundNamesPartialAccountList() {
        FixtureSafety.requireEmulator()
        ActivityScenario.launch(MainActivity::class.java).use {
            click("Sign in to Tapas")
            nativeClick(By.text("Sign in to fixture"), "Fixture sign-in", 20_000)
            await("fixture sign-in and settings") {
                val state = app.controller.state.value
                state.signIn is SignInState.SignedIn && state.settings != null && !state.settingsBusy && !state.siteBusy
            }
            app.fixture().callAttr("seed_partial_list_receipt", app.workspace.root.absolutePath)
            InstrumentationRegistry.getInstrumentation().runOnMainSync { app.controller.listPreference("tapas", "files") }
            await("refreshed partial Tapas card") {
                app.controller.state.value.siteCards.firstOrNull { it.site == "tapas" }?.rows?.any {
                    it.warning && it.value == "Some lists incomplete"
                } == true
            }
            click("Downloads")
            click("Details")
            await("incomplete Recent list") { device.hasObject(By.textContains("Incomplete sources: Recent")) }
            assertTrue(device.takeScreenshot(evidence.resolve("partial-account-list.png")))
            device.pressBack()
            val requestsBeforeSelection = observe().getInt("request_count")
            for (selected in listOf(false, true)) {
                InstrumentationRegistry.getInstrumentation().runOnMainSync {
                    app.controller.chooseComics(selected, "tapas", "1516")
                }
                await("issue count follows selection $selected") {
                    val card = app.controller.state.value.siteCards.firstOrNull { it.site == "tapas" }
                    card != null && card.issues.firstOrNull { it.reason == "Unsupported format" }?.count ==
                        (if (selected) "16" else null) && card.details.contains("Some unlocked episodes may be missing.")
                }
            }
            assertEquals(requestsBeforeSelection, observe().getInt("request_count"))
            app.fixture().callAttr("seed_partial_list_receipt", app.workspace.root.absolutePath, 17)
            InstrumentationRegistry.getInstrumentation().runOnMainSync { app.controller.listPreference("tapas", "files") }
            await("more selected titles") {
                app.controller.state.value.siteCards.firstOrNull { it.site == "tapas" }?.unsupportedOffset == 16
            }
            click("Details")
            click("More episodes…")
            await("last selected episode") { device.hasObject(By.textContains("Format example · Episode 17")) }
            device.pressBack()
            assertEquals(0, observe().getInt("asset_requests"))

            allowFixtureConnectionIfHeld()
            app.fixture().callAttr("seed_known_free_novel", app.workspace.root.absolutePath)
            click("Details")
            click("Retry purchase history")
            await("known novel saved after its purchase was recovered", 150_000) { exportableCount() == 1 }
            val novel = archives().single()
            assertEquals("epub", novel.extension)
            ZipFile(novel).use { zip ->
                val chapter = zip.getInputStream(zip.getEntry("EPUB/chapter.xhtml")).bufferedReader().use { it.readText() }
                assertTrue(chapter.contains(observe().getString("novel_text")))
            }
            assertFalse(observe().getBoolean("locked_reader_requested"))
        }
    }

    @Test fun ownershipChecksAndKnownDownloadsHaveSeparateEstimates() {
        FixtureSafety.requireEmulator()
        fun show(text: String) {
            // List-only mode shortens the card and can move the next label above the viewport.
            val selector = By.textContains(text)
            if (device.wait(Until.hasObject(selector), 1_500)) return
            val bounds = device.findObject(By.res("downloads-scroll"))?.visibleBounds ?: failure("Downloads not visible")
            val x = bounds.centerX()
            val top = bounds.top + bounds.height() / 3
            val bottom = bounds.centerY() + bounds.height() / 6
            // Use overlapping viewports. A fling can skip the short note between the estimates and the next site.
            for (step in 0 until 30) {
                if (device.hasObject(By.res("library-overview"))) break
                device.swipe(x, top, x, bottom, 36)
            }
            for (step in 0 until 40) {
                if (device.wait(Until.hasObject(selector), 600)) return
                if (device.hasObject(By.textStartsWith("Version "))) break
                device.swipe(x, bottom, x, top, 36)
            }
            val card = app.controller.state.value.siteCards.firstOrNull { it.site == "tapas" }
            failure("Downloads text not visible: $text (Tapas selection: ${card?.chosen}; ${card?.selectionNote})")
        }
        ActivityScenario.launch(MainActivity::class.java).use {
            click("Sign in to Tapas")
            nativeClick(By.text("Sign in to fixture"), "Fixture sign-in", 20_000)
            val controller = app.controller
            await("signed in and settings ready") {
                controller.state.value.signIn is SignInState.SignedIn && controller.state.value.settings != null &&
                    !controller.state.value.settingsBusy && !controller.state.value.siteBusy
            }
            app.fixture().callAttr("seed_remaining_work", app.workspace.root.absolutePath)
            val paid = mapOf("bought" to true, "free" to false, "limited" to false, "unclassified" to false)
            InstrumentationRegistry.getInstrumentation().runOnMainSync { controller.setDownloadTypes(paid) }
            await("paid alone saved") {
                !controller.state.value.settingsBusy &&
                    controller.state.value.settings?.downloadTypes?.associate { it.key to it.chosen } == paid
            }
            await("measured queue on the Tapas card") {
                controller.state.value.siteCards.firstOrNull { it.site == "tapas" }?.work?.let {
                    it.check == "618 series to check" && it.checkTime == "~2 hr" &&
                        it.save == "8,824 episodes to save" && it.saveTime == "~18 hr" && it.space == "~176 GB"
                } == true
            }
            show("~176 GB")
            assertTrue(device.takeScreenshot(evidence.resolve("remaining-downloads.png")))
            show("No picks needed.")
            assertTrue(device.hasObject(By.textContains("Search all 619 series for unlocks")))
            assertTrue(device.takeScreenshot(evidence.resolve("paid-scope-files.png")))
            InstrumentationRegistry.getInstrumentation().runOnMainSync { controller.listPreference("tapas", "list") }
            await("only checks shown in list mode") {
                controller.state.value.siteCards.firstOrNull { it.site == "tapas" }?.let {
                    it.listOnly && it.work?.let { work -> work.checkTime == "~2 hr" && work.save.isEmpty() && work.space.isEmpty() } == true
                } == true
            }
            show("Choose Episode files to save them automatically.")
            assertTrue(device.takeScreenshot(evidence.resolve("paid-scope-list.png")))
            show("618 series to check")
            assertFalse(device.hasObject(By.textContains("~176 GB")))
            assertTrue(device.takeScreenshot(evidence.resolve("remaining-list-only.png")))
            assertEquals(0, observe().getInt("asset_requests"))
        }
    }

    @Test fun listPaidEpisodeThenSaveOneArchive() = savePaidEpisode(chooseFolder = false)

    @Test fun chooseFolderInAnEmptyLibraryThenSaveAnUnlistedPurchase() = savePaidEpisode(chooseFolder = true)

    private fun savePaidEpisode(chooseFolder: Boolean) {
        FixtureSafety.requireEmulator()
        app.fixture().callAttr("enable_paid_history", true)
        ActivityScenario.launch(MainActivity::class.java).use {
            val controller = app.controller
            val instrumentation = InstrumentationRegistry.getInstrumentation()
            fun card() = controller.state.value.siteCards.firstOrNull { it.site == "tapas" }
            await("fresh signed-out workspace") { !controller.state.value.siteBusy &&
                controller.state.value.signIn == SignInState.SignedOut }
            click("Library")
            if (chooseFolder) {
                assertTrue(archives().isEmpty())
                enableComicsFolder(0, fromLibrary = true)
                await("empty folder enabled") { app.comicsFolder(app.currentLibraryId).state.value.phase == FolderCopyPhase.VERIFIED }
                assertEquals(0, documents().getInt("file_count"))
                assertEquals(0, observe().getInt("asset_requests"))
            } else click("Not now")
            click("Downloads")
            click("Sign in to Tapas")
            nativeClick(By.text("Sign in to fixture"), "Fixture sign-in", 20_000)
            await("fixture sign-in") { controller.state.value.signIn is SignInState.SignedIn }
            allowFixtureConnectionIfHeld()
            val paid = mapOf("bought" to true, "free" to false, "limited" to false, "unclassified" to false)
            instrumentation.runOnMainSync { controller.setDownloadTypes(paid) }
            await("paid alone defaults to thorough") {
                val settings = controller.state.value.settings
                !controller.state.value.settingsBusy && settings?.thoroughOwnership == true &&
                    settings.downloadTypes.associate { it.key to it.chosen } == paid
            }
            click(By.res("card-types-tapas"), "Tapas download choices")
            click("Download settings…")
            click(By.desc("Thorough ownership check"), "recommended ownership checkbox") { checkbox ->
                assertTrue("The recommended choice must start checked", checkbox.isChecked)
            }
            click(if (chooseFolder) "Cancel" else "Save choices")
            await("saved ownership choice") {
                val settings = controller.state.value.settings
                !controller.state.value.settingsBusy && settings != null && settings.thoroughOwnership == chooseFolder &&
                    settings.downloadTypes.associate { it.key to it.chosen } == paid
            }
            instrumentation.runOnMainSync { controller.listPreference("tapas", "list") }
            await("list mode") { card()?.listOnly == true && !controller.state.value.settingsBusy }
            startSaving()
            await("paid list ready", 180_000) { card()?.let { it.hasEpisodes && it.download == "stopped" } == true }
            assertTrue(archives().isEmpty())
            val discovered = upgradeInventory()
            assertTrue(discovered.has("9100"))
            assertEquals("Only the thorough scan should discover the comic outside history",
                chooseFolder, discovered.has("9001"))
            val series = if (chooseFolder) "1001" else "2002"
            val episode = if (chooseFolder) "9001" else "9100"
            instrumentation.runOnMainSync { controller.chooseComics(false, "tapas") }
            await("all episodes deselected") { !controller.state.value.settingsBusy &&
                !app.fixture().callAttr("upgrade_selected", app.workspace.root.absolutePath, "2002").toBoolean() }
            instrumentation.runOnMainSync { controller.chooseComics(true, "tapas", series, episode) }
            await("episode selection saved") { !controller.state.value.settingsBusy && controller.state.value.notice == null }
            instrumentation.runOnMainSync { controller.listPreference("tapas", "files") }
            if (chooseFolder) app.fixture().callAttr("release_transfer")
            await("file mode") { card()?.listOnly == false && !controller.state.value.settingsBusy }
            startSaving()
            await("single paid archive saved", 180_000) { exportableCount() == 1 }
            assertEquals(if (chooseFolder) "cbz" else "epub", archives().single().extension)
            val privateFiles = originals()
            val proof = JSONObject().put("files", privateFiles)
            if (chooseFolder) {
                await("first download verified in the chosen folder", 120_000) {
                    matchingCopy(privateFiles.getJSONObject(0)) != null
                }
                proof.put("copyId", matchingCopy(privateFiles.getJSONObject(0)))
            }
            save("paid-original.json", proof)
        }
    }

    private fun matchingCopy(original: JSONObject): String? {
        if (app.comicsFolder(app.currentLibraryId).state.value.phase != FolderCopyPhase.VERIFIED) return null
        val copies = JSONArray(documents().getString("files"))
        if (copies.length() != 1) return null
        val copy = copies.getJSONObject(0)
        return copy.getString("id").takeIf {
            copy.getLong("bytes") == original.getLong("bytes") && copy.getString("sha256") == original.getString("sha256")
        }
    }

    @Test fun optedInFolderSurvivesColdStartAndRecoversItsOriginalDocument() {
        FixtureSafety.requireEmulator()
        val before = JSONObject(evidence.resolve("paid-original.json").readText())
        assertEquals(FixtureSafety.runToken, before.getString("run_token"))
        val originals = before.getJSONArray("files")
        val existing = originals.getJSONObject(0)
        val copyId = before.getString("copyId")
        ActivityScenario.launch(MainActivity::class.java).use {
            await("signed-in library and verified copy restored", 120_000) {
                app.controller.state.value.signIn is SignInState.SignedIn &&
                    app.controller.state.value.settings?.thoroughOwnership == true && matchingCopy(existing) == copyId
            }
            val grant = app.contentResolver.persistedUriPermissions.single { it.isWritePermission }
            app.contentResolver.releasePersistableUriPermission(grant.uri,
                android.content.Intent.FLAG_GRANT_READ_URI_PERMISSION or android.content.Intent.FLAG_GRANT_WRITE_URI_PERMISSION)
            click("Library")
            await("lost grant visible in Library", 120_000) {
                device.hasObject(By.textStartsWith("Choose the folder again"))
            }
            sameOriginals(originals)
            enableComicsFolder(1, fromLibrary = true)
            await("same document verified after re-pick", 60_000) { matchingCopy(existing) == copyId }
            sameOriginals(originals)
            assertEquals(0, observe().getInt("asset_requests"))
            save("folder-recovery.json", JSONObject().put("same_document_and_bytes", true)
                .put("count", 1).put("bytes", existing.getLong("bytes")).put("sha256", existing.getString("sha256")))
        }
    }

    @Test fun paidEpisodeRemainsSingleAfterColdStart() {
        FixtureSafety.requireEmulator()
        val saved = JSONObject(evidence.resolve("paid-original.json").readText()).getJSONArray("files")
        ActivityScenario.launch(MainActivity::class.java).use {
            await("signed-in library restored") { !app.controller.state.value.siteBusy &&
                app.controller.state.value.signIn is SignInState.SignedIn }
            click("Library")
            assertFalse(device.wait(Until.hasObject(By.text("Not now")), 1500))
            assertFalse(app.comicsFolder(app.currentLibraryId).state.value.enabled)
            await("explicit ownership opt-out restored") { app.controller.state.value.settings?.thoroughOwnership == false }
            assertEquals(1, exportableCount())
            assertEquals(1, archives().size)
            sameOriginals(saved)
            assertEquals(0, observe().getInt("asset_requests"))
        }
    }

    /** Run after the previous build saved its history-only EPUB and the host updated both APKs in place. */
    @Test fun existingPaidOnlyLibraryFindsAnUnlistedPurchaseAfterUpdate() = verifyPaidLibraryUpdate(thorough = true)

    @Test fun existingExplicitOptOutStillUsesHistoryAfterUpdate() = verifyPaidLibraryUpdate(thorough = false)

    private fun verifyPaidLibraryUpdate(thorough: Boolean) {
        FixtureSafety.requireEmulator()
        val proof = JSONObject(evidence.resolve("paid-original.json").readText())
        assertEquals(FixtureSafety.runToken, proof.getString("run_token"))
        val original = proof.getJSONArray("files")
        app.fixture().callAttr("enable_paid_history", true)
        ActivityScenario.launch(MainActivity::class.java).use {
            val controller = app.controller
            await("upgraded paid-only selection and ownership preference") {
                val settings = controller.state.value.settings
                controller.state.value.signIn is SignInState.SignedIn && settings != null && settings.thoroughOwnership == thorough &&
                    settings.downloadTypes.filter { it.chosen }.map { it.key } == listOf("bought")
            }
            click(By.res("card-types-tapas"), "upgraded Tapas download choices")
            click("Download settings…")
            click(By.desc("Thorough ownership check"), "upgraded ownership checkbox") { assertEquals(thorough, it.isChecked) }
            click("Cancel")
            sameOriginals(original)
            assertEquals(1, exportableCount())
            assertEquals(0, observe().getInt("asset_requests"))
            assertFalse(app.comicsFolder(app.currentLibraryId).state.value.enabled)
            assertFalse(upgradeInventory().has("9001"))
            // The older fixture saved precisely one chosen episode. Check it survived the update
            // before allowing discovery, which in list-only mode does not acquire files.
            val selected = app.fixture().callAttr("upgrade_selected", app.workspace.root.absolutePath, "1001").toBoolean()
            assertFalse(selected)
            InstrumentationRegistry.getInstrumentation().runOnMainSync { controller.listPreference("tapas", "list") }
            await("upgraded library in list-only mode") {
                controller.state.value.siteCards.any { it.site == "tapas" && it.listOnly } && !controller.state.value.settingsBusy
            }
            startSaving()
            await("paid-only list finished after the upgrade", 180_000) {
                observe().getInt("purchase_history_pages") > 0 &&
                    controller.state.value.siteCards.any { it.site == "tapas" && it.hasEpisodes && it.download == "stopped" }
            }
            val inventory = upgradeInventory()
            assertTrue(inventory.has("9100"))
            assertEquals(thorough, inventory.has("9001"))
            sameOriginals(original)
            assertEquals(0, observe().getInt("asset_requests"))
            save("paid-upgrade-result.json", JSONObject().put("private_sha256", original.getJSONObject(0).getString("sha256"))
                .put("thorough", thorough).put("new_episode_observed", inventory.has("9001")))
        }
    }

    @Test fun prepareTransferAndWaitForHostStop() {
        FixtureSafety.requireEmulator()
        // The existing native gate executes this required browser boundary too;
        // merely compiling BrowserSurfaceTest is not isolation/viewport evidence.
        BrowserSurfaceTest().readingWindowHasAViewportAndPageScriptsCannotReachItsCommandWorld()
        ActivityScenario.launch(MainActivity::class.java).use { scenario ->
          try {
            stage("cold_start")
            await("cold signed-out startup") { !app.controller.state.value.siteBusy &&
                app.controller.state.value.signIn == SignInState.SignedOut }
            assertEquals(DownloadState.Held, app.controller.state.value.download)
            assertEquals(0, observe().getInt("asset_requests"))
            click("Sign in to Tapas")
            nativeClick(By.text("Sign in to fixture"), "Fixture sign-in", 20_000)
            await("verified native sign-in") { app.controller.state.value.signIn is SignInState.SignedIn }
            assertEquals(0, observe().getInt("asset_requests"))
            assertEquals(0, app.readingSurfaceCreations.get())
            stage("signed_in")
            allowFixtureConnectionIfHeld()
            startSaving()
            await("real asset transfer blocked", terminal = { app.controller.state.value.download is DownloadState.Failed }) {
                observe().getBoolean("blocked_transfer")
            }
            assertTrue(app.controller.state.value.download is DownloadState.Running ||
                app.controller.state.value.download is DownloadState.Planning)
            stage("transfer_blocked")
            val controller = app.controller
            recreateObserved()
            assertSame(controller, app.controller)
            if (!observe().getBoolean("blocked_transfer")) failure("Transfer did not remain blocked across recreation")
            click("Pause")
            await("production Pause cancellation", 10_000) {
                app.fixture().callAttr("pause_requested", app.workspace.root.absolutePath).toBoolean()
            }
            app.fixture().callAttr("release_transfer")
            await("paused import settles", 20_000) {
                val state = JSONObject(app.bridge.dispatch("worker_status", JSONObject()
                    .put("session_root", app.workspace.session.absolutePath).toString()))
                state.optJSONObject("result")?.optString("state") == "ready"
            }
            assertTrue(archives().none { it.extension == "cbz" })
            stage("paused")
            openSetting("Download preferences")
            click("Fast")
            await("stored native Fast choice") { app.controller.state.value.settings?.speed == "fast" &&
                app.controller.state.value.settings?.speeds?.any { it.key == "fast" && it.available } == true }
            click("Downloads")
            stage("acquiring_archives")
            startSaving()
            await("complete comic and novel catalog records", 180_000,
                terminal = { app.controller.state.value.download is DownloadState.Failed }) { exportableCount() == 2 }
            await("real Recent/Free browser pagination and native Fast engine", 90_000) {
                val facts = observe()
                facts.getJSONArray("recent_pages").length() >= 2 && facts.getJSONArray("free_pages").length() >= 2 &&
                    facts.getInt("fast_asset_clients") > 0
            }
            // Pause leaves the library ready for the separate export journey.
            val paused = clickIfPresent(By.text("Pause"), 2_000)
            verifyOutputs()
            click("Library")
            stage("choosing_export_tree")
            pickTree()
            stage("export_tree_granted")
            documents("arm")
            val before = originals()
            click("Export all")
            await("real SAF copy blocked", 20_000) { documents().getBoolean("blocked") }
            val partial = documents()
            val original = archives().single { it.extension == "cbz" }
            assertTrue(partial.getLong("partial_bytes") in 1L until original.length())
            assertEquals(ExportPhaseUi.RUNNING, app.exports.panel.value.phase)
            assertTrue(journal().all().any { it.state == JournalState.COPYING })
            assertTrue(device.takeScreenshot(evidence.resolve("copy-blocked.png")))
            save("ready.json", JSONObject().put("phase", "copy_blocked").put("originals", before)
                .put("expected_cbz_bytes", original.length()).put("partial_bytes", partial.getLong("partial_bytes"))
                .put("document_id", partial.getString("document_id")).put("native_pause_verified", true)
                .put("native_recreation_verified", true).put("comic_and_novel_verified", true)
                .put("native_fast_verified", true).put("native_discovery_verified", true).put("user_paused", paused))
            // The fleet coordinator independently verifies the live partial/journal,
            // then kills this process. Returning normally is a failed interruption gate.
            stage("copy_blocked")
            SystemClock.sleep(150_000)
            fail("The host did not stop the app while the export was in flight.")
          } catch (error: Throwable) {
            if (!evidence.resolve("timeout.json").exists()) runCatching { captureFailure(error.toString()) }
            throw error
          }
        }
    }

    @Test fun recoverAfterHostStopWithoutGo() {
        FixtureSafety.requireEmulator()
        val before = JSONObject(evidence.resolve("ready.json").readText())
        assertEquals(FixtureSafety.runToken, before.getString("run_token"))
        // A download the user paused reads as paused after the stop; either way nothing resumes without Go.
        val stopped = if (before.getBoolean("user_paused")) DownloadState.Paused("user") else DownloadState.Held
        ActivityScenario.launch(MainActivity::class.java).use { scenario ->
            await("restored native sign-in") { app.controller.state.value.signIn is SignInState.SignedIn &&
                !app.controller.state.value.siteBusy }
            assertEquals(stopped, app.controller.state.value.download)
            assertEquals(0, app.readingSurfaceCreations.get())
            assertEquals(0, observe().getInt("asset_requests"))
            assertTrue(journal().all().any { row -> row.state == JournalState.COPYING })
            documents("abandon") // Close the old provider pipe before opening the same document again.
            sameOriginals(before.getJSONArray("originals"))
            click("Library")
            openExport()
            click("Export all")
            await("verified SAF recovery", 30_000) { app.exports.panel.value.phase == ExportPhaseUi.ALL_VERIFIED }
            val expected = before.getJSONArray("originals")
            val target = JSONArray(documents().getString("files"))
            assertEquals(2, target.length())
            for (index in 0 until expected.length()) {
                val source = expected.getJSONObject(index)
                assertEquals(1, (0 until target.length()).count { at ->
                    val copy = target.getJSONObject(at)
                    copy.getLong("bytes") == source.getLong("bytes") && copy.getString("sha256") == source.getString("sha256")
                })
            }
            assertTrue((0 until target.length()).any { index ->
                target.getJSONObject(index).getString("id") == before.getString("document_id")
            })
            val completed = journal().all()
            assertEquals(2, completed.size)
            assertTrue(completed.all { row -> row.state == JournalState.VERIFIED })
            sameOriginals(expected)
            assertEquals(0, observe().getInt("asset_requests"))
            assertEquals(stopped, app.controller.state.value.download)
            assertTrue(device.takeScreenshot(evidence.resolve("recovered.png")))
            // Opting into a manual export's folder verifies its documents without adding another copy.
            val folder = app.comicsFolder(app.currentLibraryId)
            assertFalse(folder.state.value.enabled)
            enableComicsFolder(expected.length())
            await("verified automatic copies in existing export folder", 60_000) {
                folder.state.value.phase == io.github.bcrute.comicarchiver.export.FolderCopyPhase.VERIFIED
            }
            fun exportedFiles() = JSONArray(documents().getString("files"))
            fun identities(rows: JSONArray) = (0 until rows.length()).map { index ->
                val file = rows.getJSONObject(index)
                file.getString("id") to file.getString("sha256")
            }.sortedBy { it.first }
            assertEquals(identities(target), identities(exportedFiles()))
            click("Turn off copies")
            assertFalse(folder.state.value.enabled)
            assertEquals(identities(target), identities(exportedFiles()))
            sameOriginals(expected)
            assertEquals(0, observe().getInt("asset_requests"))
            click("Library")
            val libraryProof = verifyWorkingLibraryChange(stopped)
            save("result.json", JSONObject().put("phase", "recovered").put("held_without_go", true)
                .put("originals_unchanged", true).put("same_partial_document_recovered", true)
                .put("verified_exports", 2).put("comic_and_novel_verified", true).apply {
                    libraryProof.keys().forEach { key -> put(key, libraryProof.get(key)) }
                })
        }
    }

    private fun upgradeInventory() =
        JSONObject(app.fixture().callAttr("upgrade_inventory", app.workspace.root.absolutePath).toString())

    @Test fun prepareActualDownloadForPackageUpgrade() {
        FixtureSafety.requireEmulator()
        ActivityScenario.launch(MainActivity::class.java).use {
            await("cold old app") { !app.controller.state.value.siteBusy &&
                app.controller.state.value.signIn == SignInState.SignedOut }
            click("Sign in to Tapas")
            nativeClick(By.text("Sign in to fixture"), "Fixture sign-in", 20_000)
            await("old fixture signed in") { app.controller.state.value.signIn is SignInState.SignedIn }
            allowFixtureConnectionIfHeld()
            app.fixture().callAttr("release_transfer")
            startSaving()
            await("existing CBZ and EPUB committed", 180_000) { exportableCount() == 2 }
            clickIfPresent(By.text("Pause"), 2_000)
            await("first download no longer running", 25_000) {
                val state = app.controller.state.value.download
                state !is DownloadState.Running && state != DownloadState.Planning
            }
            verifyOutputs()
            val before = originals()
            app.fixture().callAttr("set_upgrade_pending", true)
            app.fixture().callAttr("seed_upgrade_episode", app.workspace.root.absolutePath)
            InstrumentationRegistry.getInstrumentation().runOnMainSync { app.controller.go() }
            await("new episode blocked during its asset transfer", 180_000) {
                observe().getBoolean("blocked_transfer") && upgradeInventory().optString("9002") == "downloading"
            }
            assertTrue(app.controller.state.value.download is DownloadState.Running ||
                app.controller.state.value.download is DownloadState.Planning)
            sameOriginals(before)
            assertTrue(device.takeScreenshot(evidence.resolve("upgrade-active.png")))
            save("upgrade-ready.json", JSONObject().put("originals", before)
                .put("pending_status", upgradeInventory().getString("9002"))
                .put("asset_requests", observe().getInt("asset_requests")))
            // The fleet installs the new APK here, while the stream is still blocked.
            SystemClock.sleep(100_000)
            fail("The package installer did not interrupt the active download.")
        }
    }

    @Test fun recoverActualDownloadAfterPackageUpgrade() {
        FixtureSafety.requireEmulator()
        val before = JSONObject(evidence.resolve("upgrade-ready.json").readText())
        assertEquals(FixtureSafety.runToken, before.getString("run_token"))
        ActivityScenario.launch(MainActivity::class.java).use {
            await("restored sign-in and workspace") { !app.controller.state.value.siteBusy &&
                app.controller.state.value.signIn is SignInState.SignedIn }
            val download = app.controller.state.value.download
            assertTrue("Upgrade resumed acquisition unexpectedly: $download",
                download == DownloadState.Held || download == DownloadState.Paused("user"))
            assertEquals(0, observe().getInt("asset_requests"))
            assertTrue(upgradeInventory().optString("9002") in setOf("downloading", "queued"))
            val saved = before.getJSONArray("originals")
            sameOriginals(saved)
            fun selected(id: String) = app.fixture().callAttr("upgrade_selected",
                app.workspace.root.absolutePath, id).toBoolean()
            fun choose(id: String, wanted: Boolean) {
                InstrumentationRegistry.getInstrumentation().runOnMainSync {
                    app.controller.chooseComics(wanted, "tapas", id)
                }
                await("individual choice committed", 25_000) {
                    !app.controller.state.value.settingsBusy && selected(id) == wanted
                }
            }
            assertTrue(selected("1001"))
            assertTrue(selected("2002"))
            choose("1001", false)
            assertTrue(selected("2002"))
            sameOriginals(saved)
            choose("2002", false)
            assertFalse(selected("1001"))
            sameOriginals(saved)
            choose("1001", true)
            assertFalse(selected("2002"))
            choose("2002", true)
            sameOriginals(saved)
            assertEquals(download, app.controller.state.value.download)
            assertEquals(0, observe().getInt("asset_requests"))
            assertTrue(device.takeScreenshot(evidence.resolve("upgrade-held.png")))
            val folder = app.comicsFolder(app.currentLibraryId)
            assertFalse(folder.state.value.enabled)
            click("Library")
            click("Choose folder")
            await("preview of existing archives") { device.hasObject(By.textStartsWith("Local archives to copy: ${saved.length()} (")) }
            click("Continue to folder picker")
            await("folder picker before cancel") { device.hasObject(By.pkg(Pattern.compile("com\\.(?:android|google\\.android)\\.documentsui"))) }
            device.pressBack()
            assertFalse(folder.state.value.enabled)
            click("Not now")
            enableComicsFolder(saved.length())
            fun verifiedCopies(rows: JSONArray): Boolean {
                if (folder.state.value.phase != io.github.bcrute.comicarchiver.export.FolderCopyPhase.VERIFIED) return false
                val copies = JSONArray(documents().getString("files"))
                return (0 until rows.length()).all { i ->
                    val original = rows.getJSONObject(i)
                    (0 until copies.length()).any { j ->
                        val copy = copies.getJSONObject(j)
                        copy.getLong("bytes") == original.getLong("bytes") && copy.getString("sha256") == original.getString("sha256")
                    }
                }
            }
            await("backfilled folder bytes", 60_000) { verifiedCopies(saved) }
            sameOriginals(saved)
            assertEquals(download, app.controller.state.value.download)
            assertEquals(0, observe().getInt("asset_requests"))
            stage("upgrade_stopped_and_selection_preserved")
            app.fixture().callAttr("set_upgrade_pending", false)
            InstrumentationRegistry.getInstrumentation().runOnMainSync { app.controller.go() }
            await("interrupted episode completed", 180_000) {
                upgradeInventory().optString("9002") == "archived" && exportableCount() == 3
            }
            val after = originals()
            for (i in 0 until saved.length()) {
                assertTrue((0 until after.length()).any { after.getJSONObject(it).toString() == saved.getJSONObject(i).toString() })
            }
            await("new download copied automatically", 120_000) { verifiedCopies(after) }
            click("Turn off copies")
            assertFalse(folder.state.value.enabled)
            sameOriginals(after)
            save("upgrade-result.json", JSONObject()
                .put("preserved_archives", saved.length())
                .put("automatic_folder_copies", after.length())
                .put("comic_and_novel_choices_verified", true)
                .put("held_without_requests", true)
                .put("interrupted_episode_completed_after_continue", true))
        }
    }
}

/** Runs on the older APK. JUnit reflects over every method in this class, so keep its
 * signatures independent of application classes introduced after the ownership checkbox. */
@RunWith(AndroidJUnit4::class)
class PreviousOwnershipPreferenceTest {
    private fun await(label: String, condition: () -> Boolean) {
        val deadline = SystemClock.elapsedRealtime() + 90_000
        while (!condition()) {
            assertTrue(label, SystemClock.elapsedRealtime() < deadline)
            SystemClock.sleep(100)
        }
    }

    /** Exercises the prior checkbox build's actual durable opt-out while it is still installed. */
    @Test fun saveExplicitOwnershipOptOutBeforeUpdate() {
        FixtureSafety.requireEmulator()
        ActivityScenario.launch(MainActivity::class.java).use {
            val controller = ApplicationProvider.getApplicationContext<BetaTestApplication>().controller
            await("older build with paid only") {
                controller.state.value.signIn is SignInState.SignedIn &&
                    controller.state.value.settings?.downloadTypes?.filter { it.chosen }?.map { it.key } == listOf("bought")
            }
            val paid = controller.state.value.settings!!.downloadTypes.associate { it.key to it.chosen }
            for (on in listOf(true, false)) {
                InstrumentationRegistry.getInstrumentation().runOnMainSync { controller.setDownloadTypes(paid + ("thorough_ownership" to on)) }
                await("prior build saved ownership preference $on") {
                    !controller.state.value.settingsBusy && controller.state.value.settings?.thoroughOwnership == on
                }
            }
        }
    }
}
