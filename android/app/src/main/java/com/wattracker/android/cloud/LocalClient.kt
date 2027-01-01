package com.wattracker.android.cloud

import com.wattracker.android.BuildConfig
import com.wattracker.android.json.JsonValue
import com.wattracker.android.json.opt
import com.wattracker.android.json.optArray
import com.wattracker.android.json.optString
import java.net.URI
import kotlinx.coroutines.CancellationException
import kotlinx.coroutines.CompletableDeferred
import kotlinx.coroutines.currentCoroutineContext
import kotlinx.coroutines.ensureActive
import kotlinx.coroutines.sync.Mutex
import kotlinx.coroutines.sync.withLock

/**
 * Credentials for connecting to a local desktop server.
 */
data class LocalCredentials(
    val serverUrl: String,
    val token: String,
    val username: String? = null,
    val pairedAtMillis: Long = System.currentTimeMillis(),
) {
    override fun toString(): String =
        "LocalCredentials(serverUrl=$serverUrl, token=<redacted>, username=$username, pairedAtMillis=$pairedAtMillis)"

    companion object
}

/**
 * Failures that can occur when communicating with the local desktop backend.
 */
sealed class LocalClientException(message: String) : Exception(message) {
    class InsecureOrInvalidBaseUrl(reason: String = "The desktop address must use HTTPS") : LocalClientException(reason)
    class MissingToken : LocalClientException("The desktop token is missing")
    class Unauthorized : LocalClientException("The local device token was refused or has been revoked")
    data class UnexpectedLanding(val expected: String, val actualPath: String) :
        LocalClientException("Expected $expected, landed on $actualPath")
    data class Http(val status: Int, val path: String, val retryAfter: Double? = null) :
        LocalClientException("HTTP $status from $path")
    data class MalformedResponse(val path: String) :
        LocalClientException("Malformed response from $path")
}

private data class ActiveSession(
    val cookie: String,
    val originUrl: String,
    val token: String,
) {
    override fun toString(): String =
        "ActiveSession(cookie=[REDACTED], originUrl='$originUrl', token=[REDACTED])"
}

/**
 * Client for the rider's local desktop server reached via the connector protocol over HTTPS.
 *
 * Note: Readers map local server JSON endpoints to domain models for Step 3/4. Full fixture
 * shape pinning is done in Step 4.
 */
class LocalClient(
    private val credentialsProvider: () -> LocalCredentials? = { null },
    private val onRevoked: () -> Unit = {},
    private val transport: LocalTransport = HttpLocalTransport(),
    private val isDebug: Boolean = BuildConfig.DEBUG,
    private val clock: () -> Long = { System.currentTimeMillis() },
    private val activitiesPageSize: Int = DEFAULT_ACTIVITIES_PAGE_SIZE,
) : ReadSession {

    private data class ActivityPayloadCache(
        val activityId: Int,
        val identity: Int,
        val fetchedAt: Long,
        val payload: JsonValue,
    )

    private val authMutex = Mutex()
    private val stateLock = Any()

    @Volatile private var activeSession: ActiveSession? = null
    @Volatile private var isRevoked: Boolean = false
    @Volatile private var lastSuccessfulRead: Long? = null
    @Volatile private var sessionIdentity = 0

    /**
     * Everything read and kept for later: one slot **per route**, all guarded
     * by [stateLock].
     */
    private val cachedRoutes = HashMap<CloudRoute, CloudSnapshot>()

    /** Accumulated calendar rows across visited months, guarded by [stateLock]. */
    private var cachedCalendar: CloudSnapshot? = null

    /** The per-month views derived from [cachedCalendar], guarded by [stateLock]. */
    private val calendarCache = HashMap<CalendarMonth, CloudSnapshot>()

    /** In-flight `/api/activity/{id}` calls shared between detail and streams. */
    private val activityInFlight = HashMap<Pair<Int, Int>, CompletableDeferred<JsonValue>>()
    private var lastActivityPayload: ActivityPayloadCache? = null

    val credentials: LocalCredentials?
        get() = credentialsProvider()

    override val deviceState: CloudSession.DeviceState
        get() = when {
            isRevoked -> CloudSession.DeviceState.removed
            credentials != null -> CloudSession.DeviceState.paired
            else -> CloudSession.DeviceState.unpaired
        }

    override val isPaired: Boolean
        get() = credentials != null

    override val lastSuccess: Long?
        get() = lastSuccessfulRead

    /**
     * The identity of the local data: it changes when the desktop
     * credentials are replaced or revoked ([reset] is the app's hook for
     * both), the same contract as the cloud's.
     */
    override val identity: Int
        get() = sessionIdentity

    /** The desktop does not scale to zero; it is either up or it is not. */
    override val mayBeWaking: Boolean
        get() = false

    override suspend fun retryNowIfWaking() {
        // The desktop does not scale to zero; there is nothing to wake.
    }

    private fun resetLocked() {
        activeSession = null
        lastSuccessfulRead = null
        sessionIdentity += 1
        cachedRoutes.clear()
        cachedCalendar = null
        calendarCache.clear()
        lastActivityPayload = null
    }

    fun reset() {
        synchronized(stateLock) {
            resetLocked()
        }
    }

    fun markRemoved() {
        synchronized(stateLock) {
            isRevoked = true
            resetLocked()
        }
    }

    /**
     * Authenticate and save new desktop credentials atomically with revocation
     * checks (#590 M26).
     */
    suspend fun pair(
        serverUrl: String,
        token: String,
        persist: (LocalCredentials) -> Unit,
    ): LocalCredentials {
        val validUrl = validateServerUrl(serverUrl, isDebug)
        val trimmedToken = token.trim()
        if (trimmedToken.isEmpty()) throw LocalClientException.MissingToken()
        val creds = LocalCredentials(serverUrl = validUrl, token = trimmedToken)

        val pairingIdentity = synchronized(stateLock) {
            resetLocked()
            sessionIdentity
        }
        return try {
            val newSession = authMutex.withLock { authenticateNetwork(creds) }
            synchronized(stateLock) {
                if (sessionIdentity != pairingIdentity) {
                    throw CancellationException("Pairing superseded")
                }
                persist(creds)
                activeSession = newSession
                isRevoked = false
                sessionIdentity += 1
                cachedRoutes.clear()
                cachedCalendar = null
                calendarCache.clear()
                lastActivityPayload = null
            }
            creds
        } catch (e: Exception) {
            synchronized(stateLock) {
                if (sessionIdentity == pairingIdentity) {
                    resetLocked()
                }
            }
            throw e
        }
    }

    /** Clear local session state and stored credentials under [stateLock]. */
    fun removeLocal(clear: () -> Unit) {
        synchronized(stateLock) {
            isRevoked = false
            resetLocked()
            clear()
        }
    }

    internal fun setSessionCookieForTesting(cookie: String?, originUrl: String? = null) {
        synchronized(stateLock) {
            activeSession = if (cookie != null) {
                val cred = credentials
                val url = originUrl ?: cred?.let { runCatching { validateServerUrl(it.serverUrl, isDebug) }.getOrNull() } ?: ""
                val tok = cred?.token?.trim() ?: ""
                ActiveSession(cookie, url, tok)
            } else null
        }
    }

    override suspend fun cached(route: CloudRoute): CloudSnapshot? =
        cached(route, if (route == CloudRoute.Calendar) CalendarMonth.current(clock()) else null)

    /**
     * The month-viewed cache, mirroring the iOS `LocalBackend.cached(_:month:)`:
     * a calendar read is one month, so a screen asking for a month gets that
     * month's rows, and asking with no month means asking for the month the
     * rider is in right now. An empty month is no cache at all -- the screens
     * show "no data" honestly rather than a blank grid that looks synced.
     */
    override suspend fun cached(route: CloudRoute, month: CalendarMonth?): CloudSnapshot? {
        if (route != CloudRoute.Calendar) return synchronized(stateLock) { cachedRoutes[route] }
        val wanted = month ?: CalendarMonth.current(clock())
        synchronized(stateLock) {
            calendarCache[wanted]?.let { return it }
            val accumulated = cachedCalendar ?: return null
            val items = accumulated.items.filter { calendarMonthOf(it) == wanted }
            if (items.isEmpty()) return null
            val view = CloudSnapshot(CloudRoute.Calendar, accumulated.revision, items, accumulated.source, accumulated.asOf)
            calendarCache[wanted] = view
            return view
        }
    }

    /**
     * Authenticate with the local server using the connector token.
     * Mints a single-use ticket via POST /api/connector/session, redeems it via
     * GET /connector/session?token=..., and saves the session cookie in memory.
     *
     * Side-effect free with respect to stored credentials: does not call [onRevoked].
     * Revocation handling is performed by the caller ([getJson]) during read operations.
     */
    suspend fun authenticate(cred: LocalCredentials = requireCredentials()): String {
        val newSession = authMutex.withLock { authenticateNetwork(cred) }
        synchronized(stateLock) {
            activeSession = newSession
            isRevoked = false
        }
        return newSession.cookie
    }

    private suspend fun authenticateNetwork(cred: LocalCredentials): ActiveSession {
        val validUrl = validateServerUrl(cred.serverUrl, isDebug)
        val token = cred.token.trim()
        if (token.isEmpty()) throw LocalClientException.MissingToken()

        // Step 1: Mint a session ticket
        val pairReq = LocalRequest(
            method = "POST",
            url = "$validUrl/api/connector/session",
            headers = mapOf(
                "Authorization" to "Bearer $token",
                "Accept" to "application/json",
            ),
        )
        val pairResp = transport.send(pairReq)
        if (pairResp.status == 401) {
            throw LocalClientException.Unauthorized()
        }
        if (pairResp.status !in 200..299) {
            throw LocalClientException.Http(pairResp.status, "/api/connector/session", pairResp.retryAfterSeconds)
        }

        val ticketJson = runCatching { JsonValue.parse(pairResp.body.toString(Charsets.UTF_8)) }.getOrNull()
            as? JsonValue.Object ?: throw LocalClientException.MalformedResponse("/api/connector/session")
        val ticket = ticketJson.optString("ticket")
            ?: throw LocalClientException.MalformedResponse("/api/connector/session")

        // Step 2: Redeem ticket for session cookie
        val redeemUrl = "$validUrl/connector/session?token=${URI(null, null, ticket, null).rawSchemeSpecificPart}"
        val redeemReq = LocalRequest(
            method = "GET",
            url = redeemUrl,
        )
        val redeemResp = transport.send(redeemReq)
        if (redeemResp.status == 401) {
            throw LocalClientException.Unauthorized()
        }
        if (redeemResp.status != 303) {
            throw LocalClientException.Http(redeemResp.status, "/connector/session", redeemResp.retryAfterSeconds)
        }

        val cookieValue = selectSessionCookie(redeemResp.setCookies)
        val locationHeader = redeemResp.location
        val cleanLandingPath = sanitizePath(locationHeader ?: redeemResp.url)
        if (cookieValue.isNullOrBlank() || !isExpectedRootLanding(locationHeader, validUrl)) {
            throw LocalClientException.UnexpectedLanding("/", cleanLandingPath)
        }

        return ActiveSession(cookieValue, validUrl, token)
    }

    override suspend fun load(route: CloudRoute): CloudSnapshot =
        load(route, if (route == CloudRoute.Calendar) CalendarMonth.current(clock()) else null)

    override suspend fun load(route: CloudRoute, month: CalendarMonth?): CloudSnapshot {
        val (cred, readIdentity) = snapshotCredentials()
        val validUrl = validateServerUrl(cred.serverUrl, isDebug)
        val requestedMonth = if (route == CloudRoute.Calendar) month ?: CalendarMonth.current(clock()) else null

        val items = when (route) {
            CloudRoute.Dashboard -> loadDashboard(cred, validUrl, readIdentity)
            CloudRoute.Volume -> loadVolume(cred, validUrl, readIdentity)
            CloudRoute.Curve -> loadCurve(cred, validUrl, readIdentity)
            CloudRoute.Profile -> loadProfile(cred, validUrl, readIdentity)
            CloudRoute.Activities -> loadActivities(cred, validUrl, readIdentity)
            CloudRoute.Calendar -> loadCalendar(cred, validUrl, requestedMonth!!, readIdentity)
            CloudRoute.Races -> loadRaces(cred, validUrl, CalendarMonth.current(clock()), readIdentity)
        }

        val snapshot = CloudSnapshot(
            route = route,
            revision = 1,
            items = items,
            source = CloudSnapshot.Source.network,
            asOf = clock(),
        )
        storeSnapshot(snapshot, requestedMonth, readIdentity)
        return snapshot
    }

    override suspend fun activityDetail(activityId: Int): ActivityDetail {
        val json = fetchActivityJson(activityId)
        return ActivityDetail.fromJson(json)
    }

    override suspend fun activityStreams(activityId: Int): ActivityStreams {
        val json = fetchActivityJson(activityId)
        val streamsObj = (json.opt("streams") as? JsonValue.Object)
            ?: ((json.opt("data") as? JsonValue.Object)?.opt("streams") as? JsonValue.Object)
            ?: (json as? JsonValue.Object)

        val timeMin = (streamsObj?.opt("t") as? JsonValue.Array)?.values?.map { (it as? JsonValue.Number)?.value }
        val timeSec = timeMin?.map { min -> min?.let { it * 60.0 } }
        val power = (streamsObj?.opt("power") as? JsonValue.Array)?.values?.map { (it as? JsonValue.Number)?.value }
        val hr = (streamsObj?.opt("heartrate") as? JsonValue.Array)?.values?.map { (it as? JsonValue.Number)?.value }
        val cad = (streamsObj?.opt("cadence") as? JsonValue.Array)?.values?.map { (it as? JsonValue.Number)?.value }
        val alt = (streamsObj?.opt("altitude") as? JsonValue.Array)?.values?.map { (it as? JsonValue.Number)?.value }

        return ActivityStreams(
            streams = ActivityStreams.Channels(
                time = timeSec,
                power = power,
                heartrate = hr,
                cadence = cad,
                altitude = alt,
            ),
        )
    }

    private suspend fun fetchActivityJson(activityId: Int): JsonValue {
        while (true) {
            currentCoroutineContext().ensureActive()
            val (cred, readIdentity) = snapshotCredentials()
            val validUrl = validateServerUrl(cred.serverUrl, isDebug)
            val key = activityId to readIdentity
            val (deferred, isLeader) = synchronized(stateLock) {
                val cached = lastActivityPayload
                if (cached != null &&
                    cached.activityId == activityId &&
                    cached.identity == readIdentity &&
                    clock() - cached.fetchedAt <= ACTIVITY_SHARE_WINDOW_MS
                ) {
                    return cached.payload
                }
                val existing = activityInFlight[key]
                if (existing != null && !existing.isCancelled) {
                    existing to false
                } else {
                    if (existing != null) {
                        activityInFlight.remove(key)
                    }
                    val created = CompletableDeferred<JsonValue>()
                    activityInFlight[key] = created
                    created to true
                }
            }
            if (!isLeader) {
                return try {
                    deferred.await()
                } catch (_: CancellationException) {
                    // Only inherit cancellation when this waiter itself was cancelled.
                    // If the leader was cancelled (e.g. a superseded pull-to-refresh),
                    // remove the dead entry and start a fresh fetch for active readers.
                    currentCoroutineContext().ensureActive()
                    synchronized(stateLock) {
                        if (activityInFlight[key] === deferred) {
                            activityInFlight.remove(key)
                        }
                    }
                    continue
                }
            }
            return try {
                val json = getJson(cred, validUrl, "/api/activity/$activityId", readIdentity = readIdentity)
                synchronized(stateLock) {
                    if (sessionIdentity == readIdentity) {
                        lastActivityPayload = ActivityPayloadCache(activityId, readIdentity, clock(), json)
                    }
                    if (activityInFlight[key] === deferred) {
                        activityInFlight.remove(key)
                    }
                }
                deferred.complete(json)
                json
            } catch (t: Throwable) {
                synchronized(stateLock) {
                    if (activityInFlight[key] === deferred) {
                        activityInFlight.remove(key)
                    }
                }
                deferred.completeExceptionally(t)
                throw t
            }
        }
    }

    private suspend fun loadDashboard(cred: LocalCredentials, baseUrl: String, readIdentity: Int): List<CloudItem> {
        val items = mutableListOf<CloudItem>()
        var successCount = 0
        var lastError: Throwable? = null
        var stateError: Throwable? = null

        try {
            val stateJson = getJson(cred, baseUrl, "/api/state", readIdentity = readIdentity)
            val trainingState = TrainingState.fromJson(stateJson)
            items.add(CloudItem("training-state", CloudKind.TrainingState, 1, deleted = false, payload = CloudPayload.TrainingState(trainingState)))
            successCount++
        } catch (e: Exception) {
            if (e is CancellationException) throw e
            stateError = e
            lastError = e
        }

        try {
            val loadJson = getJson(cred, baseUrl, "/api/load", mapOf("months" to "12"), readIdentity = readIdentity)
            if (loadJson is JsonValue.Array) {
                loadJson.values.forEachIndexed { idx, elem ->
                    if (elem is JsonValue.Object) {
                        val lp = LoadPoint.fromJson(elem)
                        items.add(CloudItem("load-point-$idx", CloudKind.LoadPoint, 1, deleted = false, payload = CloudPayload.LoadPoint(lp)))
                    }
                }
            }
            successCount++
        } catch (e: Exception) {
            if (e is CancellationException) throw e
            lastError = e
        }

        try {
            val curveJson = getJson(cred, baseUrl, "/api/curve", readIdentity = readIdentity)
            val curve = PowerCurve.fromJson(curveJson)
            items.add(CloudItem("power-curve", CloudKind.Curve, 1, deleted = false, payload = CloudPayload.Curve(curve)))
            successCount++
        } catch (e: Exception) {
            if (e is CancellationException) throw e
            lastError = e
        }

        try {
            val activitiesJson = getJson(
                cred,
                baseUrl,
                "/api/activities",
                mapOf("limit" to "5", "offset" to "0"),
                readIdentity = readIdentity,
            )
            if (activitiesJson is JsonValue.Array) {
                activitiesJson.values.take(5).forEachIndexed { idx, elem ->
                    if (elem is JsonValue.Object) {
                        val summary = ActivitySummary.fromJson(elem)
                        items.add(CloudItem("activity-${summary.id ?: idx}", CloudKind.Activity, 1, deleted = false, payload = CloudPayload.Activity(summary)))
                    }
                }
            }
            successCount++
        } catch (e: Exception) {
            if (e is CancellationException) throw e
            lastError = e
        }

        if (stateError != null && items.none { it.kind == CloudKind.TrainingState }) {
            throw stateError
        }
        val err = lastError
        if (successCount == 0 && err != null) {
            throw err
        }
        return items
    }

    private suspend fun loadVolume(cred: LocalCredentials, baseUrl: String, readIdentity: Int): List<CloudItem> {
        val json = getJson(cred, baseUrl, "/api/volume", readIdentity = readIdentity)
        val weeksArr = json.optArray("weeks") ?: (json as? JsonValue.Array)?.values ?: return emptyList()
        return weeksArr.mapIndexedNotNull { idx, elem ->
            (elem as? JsonValue.Object)?.let { obj ->
                val vw = VolumeWeek.fromJson(obj)
                CloudItem("volume-week-$idx", CloudKind.VolumeWeek, 1, deleted = false, payload = CloudPayload.VolumeWeek(vw))
            }
        }
    }

    private suspend fun loadCurve(cred: LocalCredentials, baseUrl: String, readIdentity: Int): List<CloudItem> {
        val json = getJson(cred, baseUrl, "/api/curve", readIdentity = readIdentity)
        val curve = PowerCurve.fromJson(json)
        return listOf(CloudItem("power-curve", CloudKind.Curve, 1, deleted = false, payload = CloudPayload.Curve(curve)))
    }

    private suspend fun loadProfile(cred: LocalCredentials, baseUrl: String, readIdentity: Int): List<CloudItem> {
        val json = getJson(cred, baseUrl, "/api/state", readIdentity = readIdentity)
        val profile = RiderProfile.fromJson(json)
        return listOf(CloudItem("rider-profile", CloudKind.Profile, 1, deleted = false, payload = CloudPayload.Profile(profile)))
    }

    private suspend fun loadActivities(cred: LocalCredentials, baseUrl: String, readIdentity: Int): List<CloudItem> {
        val items = mutableListOf<CloudItem>()
        val seenIds = HashSet<Double>()
        var offset = 0
        var pageSize = activitiesPageSize.coerceAtLeast(1)
        var pageCount = 0

        while (pageCount < MAX_ACTIVITIES_PAGES) {
            val json = try {
                getJson(
                    cred,
                    baseUrl,
                    "/api/activities",
                    mapOf("limit" to pageSize.toString(), "offset" to offset.toString()),
                    readIdentity = readIdentity,
                )
            } catch (e: LocalResponseTooLargeException) {
                if (e.serverPaged && pageSize > 1) {
                    pageSize = maxOf(1, pageSize / 2)
                    continue
                }
                throw e
            }
            val pageArr = (json as? JsonValue.Array)?.values ?: json.optArray("activities") ?: break
            if (pageArr.isEmpty()) break

            var addedOnPage = 0
            pageArr.forEachIndexed { idx, elem ->
                (elem as? JsonValue.Object)?.let { obj ->
                    val summary = ActivitySummary.fromJson(obj)
                    val id = summary.id
                    if (id == null || seenIds.add(id)) {
                        items.add(
                            CloudItem(
                                "activity-${id ?: (offset + idx)}",
                                CloudKind.Activity,
                                1,
                                deleted = false,
                                payload = CloudPayload.Activity(summary),
                            ),
                        )
                        addedOnPage++
                    }
                }
            }

            // Fewer rows than requested means final page. More rows than
            // requested (or a repeat page with no new ids) means an older
            // server ignored limit/offset and returned the full history.
            if (pageArr.size < pageSize || pageArr.size > pageSize || addedOnPage == 0) {
                break
            }
            offset += pageArr.size
            pageCount++
        }
        return items
    }

    private suspend fun loadCalendar(cred: LocalCredentials, baseUrl: String, month: CalendarMonth, readIdentity: Int): List<CloudItem> {
        val json = getJson(
            cred, baseUrl, "/api/calendar",
            mapOf("year" to month.year.toString(), "month" to month.month.toString()),
            readIdentity = readIdentity,
        )
        val weeksArr = json.optArray("weeks") ?: return emptyList()
        val days = mutableListOf<CloudItem>()
        weeksArr.forEach { weekElem ->
            (weekElem as? JsonValue.Array)?.values?.forEach { dayElem ->
                (dayElem as? JsonValue.Object)?.let { dayObj ->
                    val cd = CalendarDay.fromJson(dayObj)
                    val date = cd.date ?: return@let
                    if (CalendarMonth.fromISODate(date) != month) return@let
                    days.add(
                        CloudItem(
                            "calendar-$date", CloudKind.CalendarDay, 1,
                            deleted = false, payload = CloudPayload.CalendarDay(cd),
                        ),
                    )
                }
            }
        }
        return days
    }

    private fun storeSnapshot(snapshot: CloudSnapshot, month: CalendarMonth?, readIdentity: Int) {
        synchronized(stateLock) {
            if (sessionIdentity != readIdentity) return
            lastSuccessfulRead = snapshot.asOf
            if (month == null) {
                cachedRoutes[snapshot.route] = snapshot
                return
            }
            val existing = cachedCalendar?.items ?: emptyList()
            val retained = existing.filter { calendarMonthOf(it) != month }
            cachedCalendar = CloudSnapshot(
                CloudRoute.Calendar, snapshot.revision, retained + snapshot.items,
                snapshot.source, snapshot.asOf,
            )
            calendarCache.clear()
            calendarCache[month] = snapshot
        }
    }

    /** The month a calendar row belongs to, or null for anything else. */
    private fun calendarMonthOf(item: CloudItem): CalendarMonth? {
        if (item.deleted) return null
        val day = (item.payload as? CloudPayload.CalendarDay)?.value ?: return null
        return CalendarMonth.fromISODate(day.date)
    }

    private suspend fun loadRaces(cred: LocalCredentials, baseUrl: String, month: CalendarMonth, readIdentity: Int): List<CloudItem> {
        val calDays = loadCalendar(cred, baseUrl, month, readIdentity)
        return calDays.filter { item ->
            val cd = (item.payload as? CloudPayload.CalendarDay)?.value
            cd?.race != null
        }
    }

    private suspend fun ensureSession(
        cred: LocalCredentials,
        baseUrl: String,
        readIdentity: Int,
        failedSession: ActiveSession?,
    ): ActiveSession = authMutex.withLock {
        val trimmedToken = cred.token.trim()
        synchronized(stateLock) {
            val current = activeSession
            if (current != null &&
                current !== failedSession &&
                current.originUrl == baseUrl &&
                current.token == trimmedToken
            ) {
                return@withLock current
            }
            if (failedSession != null && activeSession === failedSession) {
                activeSession = null
            }
        }
        val newSession = authenticateNetwork(cred)
        synchronized(stateLock) {
            val currentCred = credentialsProvider()
            val currentUrl = currentCred?.let { runCatching { validateServerUrl(it.serverUrl, isDebug) }.getOrNull() }
            if (sessionIdentity == readIdentity &&
                currentCred != null &&
                currentUrl == baseUrl &&
                currentCred.token.trim() == trimmedToken
            ) {
                activeSession = newSession
                isRevoked = false
            }
        }
        newSession
    }

    private suspend fun getJson(
        cred: LocalCredentials,
        baseUrl: String,
        path: String,
        params: Map<String, String> = emptyMap(),
        readIdentity: Int = sessionIdentity,
    ): JsonValue {
        val session = try {
            ensureSession(cred, baseUrl, readIdentity, failedSession = null)
        } catch (e: LocalClientException.Unauthorized) {
            handleRevocation(cred, baseUrl, readIdentity)
            throw e
        }
        return try {
            sendJsonWithCookie(baseUrl, path, session.cookie, params)
        } catch (_: LocalClientException.Unauthorized) {
            // Re-authenticate once on 401 or session redirect to /login.
            val refreshed = try {
                ensureSession(cred, baseUrl, readIdentity, failedSession = session)
            } catch (e: LocalClientException.Unauthorized) {
                handleRevocation(cred, baseUrl, readIdentity)
                throw e
            }
            sendJsonWithCookie(baseUrl, path, refreshed.cookie, params)
        }
    }

    private fun handleRevocation(
        attemptedCred: LocalCredentials,
        attemptedBaseUrl: String,
        attemptedIdentity: Int,
    ) {
        synchronized(stateLock) {
            if (sessionIdentity != attemptedIdentity) return
            val currentCred = credentialsProvider() ?: return
            val currentUrl = runCatching { validateServerUrl(currentCred.serverUrl, isDebug) }.getOrNull()
            if (currentUrl != attemptedBaseUrl || currentCred.token != attemptedCred.token) {
                return
            }
            isRevoked = true
            resetLocked()
            try {
                onRevoked()
            } catch (_: Exception) {
                // Next read retries if the store refused the wipe (#459 M1).
            }
        }
    }

    private suspend fun sendJsonWithCookie(
        baseUrl: String,
        path: String,
        cookie: String,
        params: Map<String, String> = emptyMap(),
    ): JsonValue {
        val queryStr = if (params.isNotEmpty()) {
            "?" + params.entries.joinToString("&") { (k, v) ->
                "${URI(null, null, k, null).rawSchemeSpecificPart}=${URI(null, null, v, null).rawSchemeSpecificPart}"
            }
        } else ""
        val req = LocalRequest(
            method = "GET",
            url = "$baseUrl$path$queryStr",
            headers = mapOf(
                "Cookie" to cookie,
                "Accept" to "application/json",
            ),
        )
        val resp = transport.send(req)

        // Detect session expiration / redirect to login (/login or /welcome)
        val loc = resp.location
        if (loc != null && (loc.contains("/login") || loc.contains("/welcome"))) {
            throw LocalClientException.Unauthorized()
        }

        if (resp.status == 401) {
            throw LocalClientException.Unauthorized()
        }
        if (resp.status !in 200..299) {
            throw LocalClientException.Http(resp.status, path, resp.retryAfterSeconds)
        }

        val bodyStr = resp.body.toString(Charsets.UTF_8)
        return runCatching { JsonValue.parse(bodyStr) }.getOrElse {
            throw LocalClientException.MalformedResponse(path)
        }
    }

    private fun snapshotCredentials(): Pair<LocalCredentials, Int> = synchronized(stateLock) {
        val cred = credentialsProvider() ?: throw LocalClientException.MissingToken()
        cred to sessionIdentity
    }

    private fun requireCredentials(): LocalCredentials {
        return credentials ?: throw LocalClientException.MissingToken()
    }

    private fun isExpectedRootLanding(location: String?, baseUrl: String): Boolean {
        if (location.isNullOrBlank()) return false
        val trimmed = location.trim()
        if (trimmed == "/" || trimmed == "") return true
        return try {
            val landing = URI(baseUrl).resolve(trimmed)
            val baseUri = URI(baseUrl)
            landing.scheme.equals(baseUri.scheme, ignoreCase = true) &&
                landing.host.equals(baseUri.host, ignoreCase = true) &&
                (landing.port == baseUri.port || (landing.port == -1 && baseUri.port == -1)) &&
                (landing.path.isNullOrEmpty() || landing.path == "/")
        } catch (_: Exception) {
            false
        }
    }

    private fun sanitizePath(urlOrPath: String): String {
        return try {
            val uri = URI(urlOrPath)
            uri.path ?: "/"
        } catch (_: Exception) {
            urlOrPath.substringBefore("?")
        }
    }

    companion object {
        private const val ACTIVITY_SHARE_WINDOW_MS = 5_000L
        internal const val DEFAULT_ACTIVITIES_PAGE_SIZE = 500
        private const val MAX_ACTIVITIES_PAGES = 1_000

        internal fun selectSessionCookie(setCookies: List<String>): String? {
            val pairs = setCookies.mapNotNull { raw ->
                raw.substringBefore(";").trim().takeIf { it.isNotEmpty() }
            }
            return pairs.firstOrNull { it.startsWith("wattracker_session=") } ?: pairs.firstOrNull()
        }

        fun validateServerUrl(inputUrl: String, isDebug: Boolean): String {
            val trimmed = inputUrl.trim().removeSuffix("/")
            if (trimmed.isEmpty()) {
                throw LocalClientException.InsecureOrInvalidBaseUrl("Enter a desktop server URL.")
            }

            val uri = runCatching { URI(trimmed) }.getOrNull()
                ?: throw LocalClientException.InsecureOrInvalidBaseUrl("Invalid server URL format.")

            val scheme = uri.scheme?.lowercase()
                ?: throw LocalClientException.InsecureOrInvalidBaseUrl("URL must include scheme (e.g. https://).")
            val host = uri.host
                ?: throw LocalClientException.InsecureOrInvalidBaseUrl("Invalid hostname in URL.")
            if (host.isEmpty()) {
                throw LocalClientException.InsecureOrInvalidBaseUrl("Invalid hostname in URL.")
            }

            if (uri.userInfo != null || uri.query != null || uri.fragment != null) {
                throw LocalClientException.InsecureOrInvalidBaseUrl("Desktop URL must not contain query or authentication parameters.")
            }
            if (uri.path != null && uri.path.isNotEmpty() && uri.path != "/") {
                throw LocalClientException.InsecureOrInvalidBaseUrl("Desktop URL path must be root (/). See README.md:540-549 for reverse proxy setup.")
            }

            if (!isDebug) {
                if (scheme != "https") {
                    throw LocalClientException.InsecureOrInvalidBaseUrl("The desktop address must use HTTPS. See README.md:540-549 for reverse proxy setup.")
                }
            } else {
                if (scheme != "https") {
                    val isLoopback = host.equals("localhost", ignoreCase = true) ||
                        host == "127.0.0.1" ||
                        host == "10.0.2.2"
                    if (scheme != "http" || !isLoopback) {
                        throw LocalClientException.InsecureOrInvalidBaseUrl("The desktop address must use HTTPS unless connecting to local debug host.")
                    }
                }
            }

            val portPart = if (uri.port != -1) ":${uri.port}" else ""
            return "$scheme://$host$portPart"
        }
    }
}
