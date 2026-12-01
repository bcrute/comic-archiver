package io.github.bcrute.comicarchiver.export

import android.app.Application
import android.content.Context
import android.content.Intent
import android.net.Uri
import io.github.bcrute.comicarchiver.runtime.PythonBridge
import kotlinx.coroutines.CoroutineScope
import kotlinx.coroutines.flow.first
import kotlinx.coroutines.runBlocking
import kotlinx.coroutines.withTimeout
import kotlinx.coroutines.yield
import org.json.JSONArray
import org.json.JSONObject
import org.junit.Assert.*
import org.junit.Test
import org.junit.runner.RunWith
import org.robolectric.RobolectricTestRunner
import org.robolectric.RuntimeEnvironment
import org.robolectric.annotation.Config
import java.io.IOException
import java.security.MessageDigest

@RunWith(RobolectricTestRunner::class)
@Config(application = Application::class, sdk = [34])
class ComicsFolderTest {
    private val context: Context get() = RuntimeEnvironment.getApplication()
    private val tree = Uri.parse("content://fixture/tree/comics")
    private val docs = FakeDocuments()

    private inner class Site(name: String, scope: CoroutineScope) : PythonBridge {
        val root = context.filesDir.resolve("work-$name")
        val runtime = SafExportRuntime(context, this, root, scope, docs, siteKey = name)
        val file = root.resolve("Library/Series/one.cbz")
        var batches = 0
        fun save(text: String) {
            file.parentFile!!.mkdirs()
            file.writeText(text)
        }

        override fun dispatch(op: String, argsJson: String): String {
            assertEquals("export_manifest", op)
            val args = JSONObject(argsJson)
            assertEquals(root.absolutePath, args.getString("root"))
            val rows = JSONArray()
            val path = "Series/one.cbz"
            val result = if (args.optBoolean("inventory")) {
                if (file.exists()) rows.put(JSONArray(listOf(path, file.length(), file.lastModified())))
                JSONObject().put("files", rows)
            } else {
                assertEquals(path, args.getJSONArray("paths").getString(0))
                batches++
                val hash = MessageDigest.getInstance("SHA-256").digest(file.readBytes()).joinToString("") { "%02x".format(it) }
                rows.put(JSONObject().put("seriesId", "series").put("episodeId", "1").put("kind", "CBZ")
                    .put("filename", file.name).put("bytes", file.length()).put("sha256", hash).put("relpath", path))
                JSONObject().put("entries", rows)
            }
            return JSONObject().put("ok", true).put("result", result).toString()
        }
    }

    private suspend fun ComicsFolder.waitFor(phase: FolderCopyPhase) {
        withTimeout(5000) { state.first { it.phase == phase } }
    }

    @Test fun optInBackfillsAndRecoversAnotherSitesNewArchiveWithoutDuplicates() = runBlocking {
        val first = Site("tapas", this)
        val second = Site("webtoon", this)
        val scope = this
        fun folder(id: String = "default") = ComicsFolder(context, id, scope, { true },
            { listOf(first.runtime, second.runtime) }, docs)
        first.save("first archive")
        context.getSharedPreferences("comicarchiver_export", 0).edit().putString("tree_uri", tree.toString()).commit()
        val offer = folder()
        offer.refresh()
        assertEquals(FolderPreview(1, first.file.length()), offer.preview())
        assertFalse(offer.state.value.enabled)
        assertTrue(docs.docs.isEmpty())
        offer.dismiss()
        val copies = folder()
        assertTrue(copies.state.value.dismissed)
        assertFalse(folder("other").state.value.dismissed)
        // A verified file from an earlier manual export must keep its document identity.
        val manual = first.runtime.copyChanged(SafExportTarget(tree.toString()), setOf("Series/one.cbz")) { false }
        assertEquals(1, manual.verified)
        val manualDocuments = docs.docs.keys.toSet()
        copies.choose(tree)
        copies.waitFor(FolderCopyPhase.VERIFIED)
        assertEquals(setOf(tree.toString()), ComicsFolder.recordedTrees(context))
        assertEquals(2, first.batches)
        assertEquals(0, second.batches)
        assertEquals(manualDocuments, docs.docs.keys)

        docs.writeFailure = IOException("full")
        second.save("second archive")
        copies.refresh()
        copies.waitFor(FolderCopyPhase.PENDING)
        assertEquals("second archive", second.file.readText())
        docs.writeFailure = null
        copies.refresh(retry = true)
        copies.waitFor(FolderCopyPhase.VERIFIED)
        assertEquals(2, first.batches)
        fun outputs() = docs.docs.values.filter { !it.isDir }.map { it.bytes!!.decodeToString() }.sorted()
        assertEquals(listOf("first archive", "second archive"), outputs())
        val flags = Intent.FLAG_GRANT_READ_URI_PERMISSION or Intent.FLAG_GRANT_WRITE_URI_PERMISSION
        context.contentResolver.releasePersistableUriPermission(tree, flags)
        val reopened = folder()
        reopened.refresh()
        reopened.waitFor(FolderCopyPhase.PICK_AGAIN)
        reopened.choose(tree)
        reopened.waitFor(FolderCopyPhase.VERIFIED)
        assertEquals(listOf("first archive", "second archive"), outputs())
        reopened.disable()
        second.save("new private file")
        folder().refresh()
        yield()
        assertEquals(listOf("first archive", "second archive"), outputs())
        assertEquals("new private file", second.file.readText())
        assertTrue(ComicsFolder.recordedTrees(context).isEmpty())
    }
}
