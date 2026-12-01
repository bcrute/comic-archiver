package io.github.bcrute.comicarchiver.runtime

import io.github.bcrute.comicarchiver.controller.SignInState
import io.github.bcrute.comicarchiver.signin.SignInVerification
import kotlinx.coroutines.CoroutineScope
import kotlinx.coroutines.Dispatchers
import kotlinx.coroutines.Job
import kotlinx.coroutines.SupervisorJob
import kotlinx.coroutines.delay
import kotlinx.coroutines.launch
import kotlinx.coroutines.sync.Mutex
import kotlinx.coroutines.sync.withLock
import kotlinx.coroutines.withContext
import org.json.JSONObject
import kotlin.coroutines.CoroutineContext

/**
 * The engine's onSettle body (the native seam the UI line's MainActivity fills in): the
 * embedded core's verified who-am-i through the bridge decides — cookie presence never
 * does. A tagged probe prepares verification without writing a session. Only the
 * engine's current-session verified callback performs the separate bounded commit.
 * Cancellation or a stale callback therefore cannot leave a new sign-in record.
 *
 * The first settle usually happens on the site's anonymous cookies while the person is
 * still typing, so the desktop sign-in window's shape is kept: the question is asked
 * again every [retryMs] — exactly one network probe in flight at a time, also across a
 * replacement loop, because cancellation cannot interrupt a blocking dispatch (the
 * earlier loop is cancelled and joined, and the dispatch gate serialises the question
 * itself) — and a "not yet signed in" answer never ends anything; the session's own
 * bound (the engine's 900-second limit, Back, or a cancelled session) does. Only a
 * bridge that cannot even ask the question reports terminal signin_unavailable.
 *
 * The engine's answers are delivered on [engineContext] (the main dispatcher in the
 * app), so the session check and the state transition cannot race the main-thread
 * cancel/start/timeout paths. The loop only ever asks the store for headers — it clears
 * nothing, so stopping it (bound, Back, activity gone) leaves the owner's cookies
 * exactly as they are. [settled] is called from the main thread only, so replacement
 * ordering is serial by construction.
 */
/** The sign-in answer for an account the library was not saved from. */
const val ACCOUNT_MISMATCH = "account_mismatch"

class SignInProbe(
    private val bridge: PythonBridge,
    private val sessionRoot: String,
    private val retryMs: Long = 3_000L,
    private val engineContext: CoroutineContext = Dispatchers.Main,
    private val siteKey: String = "tapas",
) {
    private val scope = CoroutineScope(SupervisorJob() + Dispatchers.IO)
    private val dispatchGate = Mutex()

    @Volatile private var loop: Job? = null

    /** Call as the engine's onSettle; runs off the main thread and answers the engine. */
    fun settled(engine: SignInVerification, profileHasCookies: Boolean = false) {
        val session = engine.currentSession()
        val prior = loop
        prior?.cancel()
        loop = scope.launch {
            // The earlier loop's in-flight question still completes after its
            // cancellation; wait for it before this loop's first dispatch.
            prior?.join()
            ask(engine, session, profileHasCookies)
        }
    }

    private suspend fun ask(engine: SignInVerification, session: Long, profileHasCookies: Boolean) {
        while (true) {
            if (engine.currentSession() != session) return
            val state = engine.signInState()
            if (state !is SignInState.Page && state !is SignInState.Settling &&
                state !is SignInState.Restoring) return
            val answer = dispatchGate.withLock {
                // The bridge answers failures as ok=false envelopes; a throw here means
                // the question could not even be asked.
                try {
                    JSONObject(bridge.dispatch(
                        if (state is SignInState.Restoring) "signin_restore" else "signin_probe",
                        JSONObject().put("session_root", sessionRoot).put("site_key", siteKey)
                            .put("attempt", session).apply {
                                if (profileHasCookies) put("check_profile", true)
                            }.toString()))
                } catch (_: Exception) {
                    null
                }
            }
            val result = answer?.optJSONObject("result")
            when {
                answer != null && answer.optBoolean("ok") &&
                    result?.optBoolean("signed_in") == true -> {
                    withContext(engineContext) { engine.verified(session) }
                    return
                }
                answer != null && answer.optBoolean("ok") &&
                    result?.optString("reason") == ACCOUNT_MISMATCH -> {
                    // Signed in, but not to the account this library was saved from: the
                    // desktop's refusal, said at once and not asked again.
                    withContext(engineContext) { engine.verificationFailed(ACCOUNT_MISMATCH, session) }
                    return
                }
                answer != null && answer.optBoolean("ok") -> {
                    if (state is SignInState.Restoring) {
                        // Only the site's own "not signed in" asks for a new sign-in; a
                        // check that could not be made leaves the saved sign-in in place.
                        val saved = result?.optBoolean("saved") == true
                        withContext(engineContext) {
                            if (saved) engine.restoreUnconfirmed(session)
                            else if (result?.optString("reason") == "network_held") engine.restoreNetworkHeld(session)
                            else engine.restoreNotVerified(session)
                        }
                        return
                    }
                    // "Not yet signed in" (the person is still typing) or the site's own
                    // "unavailable": the page stays usable; the bound decides the rest.
                }
                else -> {
                    // The bridge could not even ask: honest terminal failure, retryable
                    // by starting the sign-in again.
                    withContext(engineContext) {
                        engine.verificationFailed("signin_unavailable", session)
                    }
                    return
                }
            }
            delay(retryMs)
        }
    }
}
