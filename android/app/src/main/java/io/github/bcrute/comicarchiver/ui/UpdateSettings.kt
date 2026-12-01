package io.github.bcrute.comicarchiver.ui

import android.content.Context
import androidx.compose.foundation.selection.toggleable
import androidx.compose.foundation.layout.Row
import androidx.compose.foundation.layout.fillMaxWidth
import androidx.compose.ui.semantics.Role
import androidx.compose.foundation.layout.Column
import androidx.compose.foundation.layout.padding
import androidx.compose.material3.Checkbox
import androidx.compose.material3.Text
import androidx.compose.material3.TextButton
import androidx.compose.runtime.Composable
import androidx.compose.runtime.LaunchedEffect
import androidx.compose.runtime.getValue
import androidx.compose.runtime.mutableStateOf
import androidx.compose.runtime.remember
import androidx.compose.runtime.rememberCoroutineScope
import androidx.compose.runtime.setValue
import androidx.compose.ui.Modifier
import androidx.compose.ui.platform.LocalContext
import androidx.compose.ui.platform.LocalUriHandler
import androidx.compose.ui.unit.dp
import com.chaquo.python.Python
import io.github.bcrute.comicarchiver.words.say
import java.io.File
import kotlinx.coroutines.CancellationException
import kotlinx.coroutines.CoroutineScope
import kotlinx.coroutines.Dispatchers
import kotlinx.coroutines.delay
import kotlinx.coroutines.launch
import kotlinx.coroutines.withContext
import org.json.JSONObject

internal interface UpdateBackend {
    fun automatic(path: String): Boolean
    fun choose(path: String, enabled: Boolean)
    fun check(current: String, path: String, force: Boolean): JSONObject
}

internal object PythonUpdateBackend : UpdateBackend {
    private fun module() = Python.getInstance().getModule("comic_archive.updates")
    override fun automatic(path: String) = module().callAttr("automatic", path).toBoolean()
    override fun choose(path: String, enabled: Boolean) { module().callAttr("set_automatic", path, enabled) }
    override fun check(current: String, path: String, force: Boolean) =
        JSONObject(module().callAttr("check_json", current, path, force).toString())
}

/** Device-local opt-in; all filesystem/Python/network work runs off the UI thread. */
class UpdateSettings internal constructor(
    private val context: Context, private val scope: CoroutineScope,
    private val backend: UpdateBackend = PythonUpdateBackend,
) {
    var automatic by mutableStateOf(false)
        private set
    var busy by mutableStateOf(false)
        private set
    var available by mutableStateOf(false)
        private set
    var message by mutableStateOf(say("updates.automatic_update_checks_are_off"))
        private set
    private val path get() = File(context.filesDir, "updates.json").absolutePath

    fun load() = run {
        automatic = withContext(Dispatchers.IO) { backend.automatic(path) }
        // The shared checker refuses any request unless this opt-in is already stored.
        result(false)
    }

    fun check() = run { result(true) }

    fun chooseAutomatic(enabled: Boolean) = run {
        withContext(Dispatchers.IO) { backend.choose(path, enabled) }
        automatic = enabled
        result(false)
    }

    private fun run(work: suspend () -> Unit) {
        if (busy) return
        busy = true
        scope.launch {
            try { work() }
            catch (cancelled: CancellationException) { throw cancelled }
            catch (_: Exception) { message = say("updates.could_not_check_or_save_update") }
            finally { busy = false }
        }
    }

    @Suppress("DEPRECATION")
    private suspend fun result(force: Boolean) {
        val result = withContext(Dispatchers.IO) {
            val current = context.packageManager.getPackageInfo(context.packageName, 0).versionName ?: "unknown"
            backend.check(current, path, force)
        }
        available = result.optString("status") == "available"
        message = when (result.optString("status")) {
            "available" -> say("updates.comic_archiver_is_available", "latest" to result.getString("latest"))
            "current" -> say("updates.you_have_the_latest_version")
            "disabled" -> say("updates.automatic_update_checks_are_off")
            else -> say("updates.could_not_check_for_updates")
        }
    }
}

@Composable
internal fun rememberUpdateSettings(ready: Boolean, backend: UpdateBackend): UpdateSettings {
    val context = LocalContext.current.applicationContext
    val scope = rememberCoroutineScope()
    val settings = remember(context, scope, backend) { UpdateSettings(context, scope, backend) }
    LaunchedEffect(ready) {
        if (ready) while (true) {
            settings.load()
            delay(24 * 60 * 60 * 1000L)
        }
    }
    return settings
}

@Composable
fun UpdateControls(settings: UpdateSettings, manual: Boolean) {
    val browser = LocalUriHandler.current
    var failed by remember { mutableStateOf(false) }
    if (manual || settings.available) Column(Modifier.padding(16.dp)) {
        Text(if (settings.busy) say("updates.checking_for_updates") else settings.message)
        if (manual) {
            Row(Modifier.fillMaxWidth().toggleable(value = settings.automatic,
                enabled = !settings.busy, role = Role.Checkbox, onValueChange = settings::chooseAutomatic)) {
                Checkbox(checked = settings.automatic, onCheckedChange = null, enabled = !settings.busy)
                Text(say("updates.check_automatically_once_a_day"))
            }
            Text(say("updates.checks_contact_comicarchiver_com"))
            TextButton(onClick = settings::check, enabled = !settings.busy) { Text(say("updates.check_for_updates")) }
        }
        if (settings.available) TextButton(onClick = {
            failed = try { browser.openUri("https://comicarchiver.com/download.html"); false }
                     catch (_: Exception) { true }
        }) { Text(say("updates.get_the_update")) }
        if (failed) Text(say("updates.could_not_open_the_download_page"))
    }
}
