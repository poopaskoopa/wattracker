package com.wattracker.android.cloud

import com.wattracker.android.json.JsonValue
import com.wattracker.android.screens.activities.RideDetailViewModel
import kotlinx.coroutines.CompletableDeferred
import kotlinx.coroutines.CoroutineScope
import kotlinx.coroutines.Dispatchers
import kotlinx.coroutines.ExperimentalCoroutinesApi
import kotlinx.coroutines.Job
import kotlinx.coroutines.NonCancellable
import kotlinx.coroutines.SupervisorJob
import kotlinx.coroutines.async
import kotlinx.coroutines.awaitAll
import kotlinx.coroutines.cancel
import kotlinx.coroutines.runBlocking
import kotlinx.coroutines.test.UnconfinedTestDispatcher
import kotlinx.coroutines.test.runTest
import kotlinx.coroutines.withContext
import org.junit.Assert.assertEquals
import org.junit.Assert.assertFalse
import org.junit.Assert.assertNotNull
import org.junit.Assert.assertNull
import org.junit.Assert.assertTrue
import org.junit.Assert.fail
import org.junit.Test
import java.io.BufferedReader
import java.io.IOException
import java.io.InputStreamReader
import java.net.InetAddress
import java.net.ServerSocket
import java.net.SocketTimeoutException
import java.net.URI
import java.util.concurrent.atomic.AtomicInteger

class LocalClientTest {

    private class FakeLocalTransport : LocalTransport {
        val requests = mutableListOf<LocalRequest>()
        var sessionTicketResponse = LocalResponse(
            status = 200,
            body = "{\"ticket\": \"test-ticket-123\"}".toByteArray(Charsets.UTF_8),
            url = "http://10.0.2.2:8000/api/connector/session",
        )
        var redeemResponse = LocalResponse(
            status = 303,
            body = ByteArray(0),
            url = "http://10.0.2.2:8000/connector/session?token=test-ticket-123",
            headers = mapOf(
                "Set-Cookie" to listOf("session=test-cookie-val; Path=/; HttpOnly"),
                "Location" to listOf("/"),
            ),
        )
        var apiStateResponse = LocalResponse(
            status = 200,
            body = "{\"ctl\": 50.0, \"atl\": 60.0, \"tsb\": -10.0, \"ftp\": 250}".toByteArray(Charsets.UTF_8),
            url = "http://10.0.2.2:8000/api/state",
        )
        var apiCalendarResponse: (String) -> LocalResponse = { url ->
            LocalResponse(status = 200, body = "{\"weeks\": []}".toByteArray(Charsets.UTF_8), url = url)
        }
        var apiActivitiesResponse = LocalResponse(
            status = 200,
            body = "[]".toByteArray(Charsets.UTF_8),
            url = "http://10.0.2.2:8000/api/activities",
        )
        /** Runs as a calendar request arrives, before it is answered. */
        var onCalendarRequest: (String) -> Unit = {}

        override suspend fun send(request: LocalRequest): LocalResponse {
            requests.add(request)
            return when {
                request.url.contains("/api/connector/session") -> sessionTicketResponse
                request.url.contains("/connector/session") -> redeemResponse
                request.url.contains("/api/calendar") -> {
                    onCalendarRequest(request.url)
                    apiCalendarResponse(request.url)
                }
                request.url.contains("/api/activities") -> apiActivitiesResponse
                request.url.contains("/api/state") -> apiStateResponse
                else -> LocalResponse(status = 200, body = "{}".toByteArray(Charsets.UTF_8), url = request.url)
            }
        }
    }

    /**
     * A `/api/calendar` body in the desktop's own shape: full Monday-first
     * weeks, adjacent-month cells included, exactly as `api_calendar`
     * publishes them.
     */
    private fun calendarBody(days: List<Pair<String, Boolean>>): String {
        val rows = days.chunked(7).joinToString(",") { week ->
            week.joinToString(",", prefix = "[", postfix = "]") { (date, inMonth) ->
                "{\"date\": \"$date\", \"day\": ${date.takeLast(2).toInt()}, \"in_month\": $inMonth, " +
                    "\"ooto\": null, \"race\": null, \"workouts\": [], \"activities\": [], \"phase\": null}"
            }
        }
        return "{\"weeks\": [$rows]}"
    }

    @Test
    fun validateServerUrlRejectsHttpInRelease() {
        try {
            LocalClient.validateServerUrl("http://example.com:8000", isDebug = false)
            fail("Expected InsecureOrInvalidBaseUrl")
        } catch (_: LocalClientException.InsecureOrInvalidBaseUrl) {
            // expected
        }
    }

    @Test
    fun validateServerUrlRejectsHttpLocalhostInRelease() {
        try {
            LocalClient.validateServerUrl("http://localhost:8000", isDebug = false)
            fail("Expected InsecureOrInvalidBaseUrl in release")
        } catch (_: LocalClientException.InsecureOrInvalidBaseUrl) {
            // expected
        }
    }

    @Test
    fun validateServerUrlRejectsInvalidPathOrQueryOrUser() {
        try {
            LocalClient.validateServerUrl("https://example.com:8000/subpath", isDebug = false)
            fail("Expected InsecureOrInvalidBaseUrl for path")
        } catch (_: LocalClientException.InsecureOrInvalidBaseUrl) {}

        try {
            LocalClient.validateServerUrl("https://example.com:8000?query=1", isDebug = false)
            fail("Expected InsecureOrInvalidBaseUrl for query")
        } catch (_: LocalClientException.InsecureOrInvalidBaseUrl) {}

        try {
            LocalClient.validateServerUrl("https://user:pass@example.com:8000", isDebug = false)
            fail("Expected InsecureOrInvalidBaseUrl for userinfo")
        } catch (_: LocalClientException.InsecureOrInvalidBaseUrl) {}
    }

    @Test
    fun validateServerUrlAllowsHttpLoopbackInDebug() {
        val url1 = LocalClient.validateServerUrl("http://localhost:8000", isDebug = true)
        assertEquals("http://localhost:8000", url1)

        val url2 = LocalClient.validateServerUrl("http://10.0.2.2:8000/", isDebug = true)
        assertEquals("http://10.0.2.2:8000", url2)
    }

    @Test
    fun validateServerUrlAllowsHttpsAnyHost() {
        val url = LocalClient.validateServerUrl("https://mywattracker.local:8443", isDebug = false)
        assertEquals("https://mywattracker.local:8443", url)
    }

    @Test
    fun authenticateMintsTicketAndRedeemsCookie() = runTest {
        val transport = FakeLocalTransport()
        val creds = LocalCredentials("http://10.0.2.2:8000", "secret-connector-token")
        val client = LocalClient(credentialsProvider = { creds }, transport = transport, isDebug = true)

        val cookie = client.authenticate()

        assertEquals("session=test-cookie-val", cookie)
        assertEquals(2, transport.requests.size)

        // Request 1: POST /api/connector/session with Bearer token
        val req1 = transport.requests[0]
        assertEquals("POST", req1.method)
        assertEquals("Bearer secret-connector-token", req1.headers["Authorization"])

        // Request 2: GET /connector/session?token=test-ticket-123
        val req2 = transport.requests[1]
        assertEquals("GET", req2.method)
        assertTrue(req2.url.contains("token=test-ticket-123"))
    }

    @Test
    fun warmStartReadCarriesCookieHeader() = runTest {
        val transport = FakeLocalTransport()
        val creds = LocalCredentials("http://10.0.2.2:8000", "token")
        val client = LocalClient(credentialsProvider = { creds }, transport = transport, isDebug = true)

        client.setSessionCookieForTesting("session=test-cookie-val")
        client.activityDetail(123)

        val lastReq = transport.requests.last()
        assertEquals("session=test-cookie-val", lastReq.headers["Cookie"])
    }

    @Test
    fun coldStartReadMintsTicketRedeemsCookieAndLoadsData() = runTest {
        val transport = FakeLocalTransport()
        val creds = LocalCredentials("http://10.0.2.2:8000", "secret-connector-token")
        val client = LocalClient(credentialsProvider = { creds }, transport = transport, isDebug = true)

        // Process starts with no cookie set. First data read automatically mints ticket, redeems cookie, and loads profile.
        val snapshot = client.load(CloudRoute.Profile)

        assertNotNull(snapshot)
        assertEquals(3, transport.requests.size)

        // Request 1: Mint
        assertEquals("POST", transport.requests[0].method)
        assertEquals("Bearer secret-connector-token", transport.requests[0].headers["Authorization"])

        // Request 2: Redeem
        assertEquals("GET", transport.requests[1].method)
        assertTrue(transport.requests[1].url.contains("token=test-ticket-123"))

        // Request 3: GET /api/state carrying minted Cookie
        assertEquals("GET", transport.requests[2].method)
        assertEquals("session=test-cookie-val", transport.requests[2].headers["Cookie"])
    }

    @Test
    fun coldStartWithMint401CallsOnRevokedAndClearsState() = runTest {
        var revokedCalled = false
        val transport = object : LocalTransport {
            override suspend fun send(request: LocalRequest): LocalResponse {
                // Cold start mint returns 401 Unauthorized
                return LocalResponse(status = 401, body = ByteArray(0), url = request.url)
            }
        }
        var creds: LocalCredentials? = LocalCredentials("http://10.0.2.2:8000", "revoked-token")
        val client = LocalClient(
            credentialsProvider = { creds },
            onRevoked = {
                revokedCalled = true
                creds = null
            },
            transport = transport,
            isDebug = true,
        )

        try {
            client.load(CloudRoute.Profile)
            fail("Expected Unauthorized exception on cold start with revoked token")
        } catch (_: LocalClientException.Unauthorized) {
            assertTrue(revokedCalled)
            assertNull(client.cached(CloudRoute.Profile))
            assertFalse(client.isPaired)
            assertEquals(CloudSession.DeviceState.removed, client.deviceState)
        }
    }

    @Test
    fun initialPairingWithBadTokenDoesNotCallOnRevoked() = runTest {
        var revokedCalled = false
        val transport = object : LocalTransport {
            override suspend fun send(request: LocalRequest): LocalResponse {
                return LocalResponse(status = 401, body = ByteArray(0), url = request.url)
            }
        }
        val client = LocalClient(
            credentialsProvider = { null },
            onRevoked = { revokedCalled = true },
            transport = transport,
            isDebug = true,
        )

        try {
            client.authenticate(LocalCredentials("http://10.0.2.2:8000", "bad-candidate-token"))
            fail("Expected Unauthorized on bad candidate token")
        } catch (_: LocalClientException.Unauthorized) {
            // Pairing attempt with bad candidate token must NOT call onRevoked
            assertFalse(revokedCalled)
        }
    }

    @Test
    fun mintOKThenRetriedRead303DoesNotCallOnRevoked() = runTest {
        var revokedCalled = false
        var mintCount = 0
        val transport = object : LocalTransport {
            override suspend fun send(request: LocalRequest): LocalResponse {
                if (request.url.contains("/api/connector/session")) {
                    mintCount++
                    return LocalResponse(status = 200, body = "{\"ticket\": \"test-ticket\"}".toByteArray(Charsets.UTF_8), url = request.url)
                }
                if (request.url.contains("/connector/session")) {
                    return LocalResponse(status = 303, body = ByteArray(0), url = request.url, headers = mapOf("Set-Cookie" to listOf("session=fresh-cookie"), "Location" to listOf("/")))
                }
                // All data reads return 303 redirect to /login
                return LocalResponse(status = 303, body = ByteArray(0), url = request.url, headers = mapOf("Location" to listOf("/login")))
            }
        }
        val creds = LocalCredentials("http://10.0.2.2:8000", "valid-token")
        val client = LocalClient(
            credentialsProvider = { creds },
            onRevoked = { revokedCalled = true },
            transport = transport,
            isDebug = true,
        )

        client.setSessionCookieForTesting("session=old-expired-cookie")

        try {
            client.load(CloudRoute.Profile)
            fail("Expected Unauthorized exception on redirect")
        } catch (_: LocalClientException.Unauthorized) {
            // Re-mint succeeded (mintCount == 1), but retried read redirected.
            // Valid token was NOT wiped because re-mint succeeded!
            assertEquals(1, mintCount)
            assertFalse(revokedCalled)
            assertTrue(client.isPaired)
        }
    }

    @Test
    fun authenticateHandles401Unauthorized() = runTest {
        val transport = FakeLocalTransport().apply {
            sessionTicketResponse = LocalResponse(status = 401, body = ByteArray(0), url = "http://10.0.2.2:8000/api/connector/session")
        }
        val creds = LocalCredentials("http://10.0.2.2:8000", "invalid-token")
        val client = LocalClient(credentialsProvider = { creds }, transport = transport, isDebug = true)

        try {
            client.authenticate()
            fail("Expected Unauthorized")
        } catch (_: LocalClientException.Unauthorized) {
            // expected
        }
    }

    @Test
    fun unexpectedLandingSanitizesTokenQuery() = runTest {
        val transport = FakeLocalTransport().apply {
            redeemResponse = LocalResponse(
                status = 303,
                body = ByteArray(0),
                url = "http://10.0.2.2:8000/connector/session?token=secret-ticket-value",
                headers = mapOf(
                    "Set-Cookie" to listOf("session=test"),
                    "Location" to listOf("/login?token=secret-ticket-value"),
                ),
            )
        }
        val creds = LocalCredentials("http://10.0.2.2:8000", "token")
        val client = LocalClient(credentialsProvider = { creds }, transport = transport, isDebug = true)

        try {
            client.authenticate()
            fail("Expected UnexpectedLanding")
        } catch (e: LocalClientException.UnexpectedLanding) {
            assertFalse(e.message?.contains("secret-ticket-value") == true)
        }
    }

    @Test
    fun loadDashboardFetchesStateAndBuildsSnapshot() = runTest {
        val transport = FakeLocalTransport()
        val creds = LocalCredentials("http://10.0.2.2:8000", "secret-connector-token")
        val client = LocalClient(credentialsProvider = { creds }, transport = transport, isDebug = true)

        val snapshot = client.load(CloudRoute.Dashboard)

        assertEquals(CloudRoute.Dashboard, snapshot.route)
        assertNotNull(snapshot)
        assertTrue(snapshot.items.isNotEmpty())
    }

    @Test
    fun loadDashboardPropagatesFailureWhenAllEndpointsFail() = runTest {
        val transport = object : LocalTransport {
            override suspend fun send(request: LocalRequest): LocalResponse {
                if (request.url.contains("/api/connector/session")) {
                    return LocalResponse(status = 200, body = "{\"ticket\": \"test-ticket\"}".toByteArray(Charsets.UTF_8), url = request.url)
                }
                if (request.url.contains("/connector/session")) {
                    return LocalResponse(status = 303, body = ByteArray(0), url = request.url, headers = mapOf("Set-Cookie" to listOf("session=cookie"), "Location" to listOf("/")))
                }
                return LocalResponse(status = 500, body = ByteArray(0), url = request.url)
            }
        }
        val creds = LocalCredentials("http://10.0.2.2:8000", "token")
        val client = LocalClient(credentialsProvider = { creds }, transport = transport, isDebug = true)

        try {
            client.load(CloudRoute.Dashboard)
            fail("Expected exception when all endpoints fail")
        } catch (_: LocalClientException.Http) {
            assertNull(client.lastSuccess)
        }
    }

    @Test
    fun sessionRedirectToLoginWithSuccessfulReAuthLoadsData() = runTest {
        var mintCount = 0
        val lastCookieCarried = mutableListOf<String?>()
        val transport = object : LocalTransport {
            override suspend fun send(request: LocalRequest): LocalResponse {
                if (request.url.contains("/api/connector/session")) {
                    mintCount++
                    return LocalResponse(status = 200, body = "{\"ticket\": \"fresh-ticket-$mintCount\"}".toByteArray(Charsets.UTF_8), url = request.url)
                }
                if (request.url.contains("/connector/session")) {
                    return LocalResponse(status = 303, body = ByteArray(0), url = request.url, headers = mapOf("Set-Cookie" to listOf("session=fresh-cookie-$mintCount"), "Location" to listOf("/")))
                }
                val cookie = request.headers["Cookie"]
                lastCookieCarried.add(cookie)
                if (cookie == "session=old-expired-cookie") {
                    // Session expired redirect to /login
                    return LocalResponse(status = 303, body = ByteArray(0), url = request.url, headers = mapOf("Location" to listOf("/login")))
                }
                // Fresh cookie returns state JSON
                return LocalResponse(status = 200, body = "{\"ctl\": 60.0, \"atl\": 70.0, \"tsb\": -10.0, \"ftp\": 260}".toByteArray(Charsets.UTF_8), url = request.url)
            }
        }

        val creds = LocalCredentials("http://10.0.2.2:8000", "valid-token")
        val client = LocalClient(credentialsProvider = { creds }, transport = transport, isDebug = true)

        // Establish initial session
        val initialCookie = client.authenticate()
        assertEquals("session=fresh-cookie-1", initialCookie)

        // Manually simulate an expired session cookie
        client.setSessionCookieForTesting("session=old-expired-cookie")

        // Load profile -> triggers 303 redirect, re-authenticates with fresh-cookie-2, and returns data
        val snapshot = client.load(CloudRoute.Profile)
        assertNotNull(snapshot)
        assertEquals(1, snapshot.items.size)
        assertEquals(2, mintCount)
        assertEquals("session=fresh-cookie-2", lastCookieCarried.last())
    }

    @Test
    fun sessionRedirectToLoginWithFailedReAuthTriggersOnRevokedAndResetsState() = runTest {
        var revokedCalled = false
        val transport = object : LocalTransport {
            override suspend fun send(request: LocalRequest): LocalResponse {
                if (request.url.contains("/api/connector/session")) {
                    // Token revoked on re-mint attempt
                    return LocalResponse(status = 401, body = ByteArray(0), url = request.url)
                }
                if (request.headers["Cookie"] == "session=old-expired-cookie") {
                    return LocalResponse(status = 303, body = ByteArray(0), url = request.url, headers = mapOf("Location" to listOf("/login")))
                }
                return LocalResponse(status = 200, body = "{}".toByteArray(Charsets.UTF_8), url = request.url)
            }
        }
        var creds: LocalCredentials? = LocalCredentials("http://10.0.2.2:8000", "revoked-token")
        val client = LocalClient(
            credentialsProvider = { creds },
            onRevoked = {
                revokedCalled = true
                creds = null
            },
            transport = transport,
            isDebug = true,
        )

        // Establish initial expired session with cached data
        client.setSessionCookieForTesting("session=old-expired-cookie")

        try {
            client.activityDetail(123)
            fail("Expected Unauthorized exception when session redirects to /login and token is revoked")
        } catch (_: LocalClientException.Unauthorized) {
            assertTrue(revokedCalled)
            assertNull(client.cached(CloudRoute.Dashboard))
            assertFalse(client.isPaired)
            assertEquals(CloudSession.DeviceState.removed, client.deviceState)
        }
    }

    @Test
    fun httpLocalTransportDoesNotFollowRedirects() = runTest {
        val serverSocket = ServerSocket(0, 1, InetAddress.getByName("127.0.0.1"))
        val port = serverSocket.localPort
        val thread = Thread {
            try {
                val socket = serverSocket.accept()
                val reader = BufferedReader(InputStreamReader(socket.getInputStream()))
                while (reader.readLine()?.isEmpty() == false) {}
                val out = socket.getOutputStream()
                out.write("HTTP/1.1 307 Temporary Redirect\r\nLocation: http://127.0.0.1:9999/other\r\nContent-Length: 0\r\n\r\n".toByteArray(Charsets.UTF_8))
                out.flush()
                socket.close()
            } catch (_: Exception) {}
        }
        thread.start()

        try {
            val transport = HttpLocalTransport()
            val response = transport.send(LocalRequest("GET", "http://127.0.0.1:$port/redirect"))
            assertEquals(307, response.status)
            assertEquals("http://127.0.0.1:9999/other", response.location)
        } finally {
            serverSocket.close()
            thread.join()
        }
    }

    @Test
    fun authenticateRejectsRedirectToExternalOrigin() = runTest {
        val transport = FakeLocalTransport().apply {
            redeemResponse = LocalResponse(
                status = 303,
                body = ByteArray(0),
                url = "http://10.0.2.2:8000/connector/session?token=test-ticket-123",
                headers = mapOf(
                    "Set-Cookie" to listOf("session=test-cookie"),
                    "Location" to listOf("https://evil.com/"),
                ),
            )
        }
        val creds = LocalCredentials("http://10.0.2.2:8000", "token")
        val client = LocalClient(credentialsProvider = { creds }, transport = transport, isDebug = true)

        try {
            client.authenticate()
            fail("Expected UnexpectedLanding for external origin")
        } catch (_: LocalClientException.UnexpectedLanding) {
            // expected
        }
    }

    @Test
    fun revokedLocalClientSurfacesDeviceStateRemoved() = runTest {
        val creds = LocalCredentials("http://10.0.2.2:8000", "token")
        val client = LocalClient(credentialsProvider = { creds }, isDebug = true)

        assertEquals(CloudSession.DeviceState.paired, client.deviceState)
        client.markRemoved()
        assertEquals(CloudSession.DeviceState.removed, client.deviceState)
    }

    @Test
    fun rePairingDuringInFlightReadDoesNotSendNewServerCookieToOldServer() = runTest {
        var revokedCalled = false
        var currentCreds: LocalCredentials? = LocalCredentials("http://10.0.2.2:8000", "server-a-token")
        val requests = mutableListOf<LocalRequest>()

        val transport = object : LocalTransport {
            override suspend fun send(request: LocalRequest): LocalResponse {
                requests.add(request)
                if (request.url.contains("10.0.2.2:8000")) {
                    // Simulate re-pairing happening while read on Server A is in flight
                    currentCreds = LocalCredentials("http://10.0.2.2:9000", "server-b-token")
                    return LocalResponse(status = 401, body = ByteArray(0), url = request.url)
                }
                if (request.url.contains("10.0.2.2:9000/api/connector/session")) {
                    return LocalResponse(status = 200, body = "{\"ticket\": \"b-ticket\"}".toByteArray(Charsets.UTF_8), url = request.url)
                }
                if (request.url.contains("10.0.2.2:9000/connector/session")) {
                    return LocalResponse(status = 303, body = ByteArray(0), url = request.url, headers = mapOf("Set-Cookie" to listOf("session=server-b-cookie"), "Location" to listOf("/")))
                }
                return LocalResponse(status = 200, body = "{}".toByteArray(Charsets.UTF_8), url = request.url)
            }
        }

        val client = LocalClient(
            credentialsProvider = { currentCreds },
            onRevoked = { revokedCalled = true },
            transport = transport,
            isDebug = true,
        )

        // Authenticate against Server A
        client.setSessionCookieForTesting("session=server-a-cookie", "http://10.0.2.2:8000")

        // In-flight read on Server A is triggered
        try {
            client.load(CloudRoute.Profile)
            fail("Expected Unauthorized for Server A read")
        } catch (_: LocalClientException.Unauthorized) {
            // Must NOT wipe Server B's credentials!
            assertFalse(revokedCalled)
            assertEquals(CloudSession.DeviceState.paired, client.deviceState)
            assertEquals("server-b-token", client.credentials?.token)
        }

        // None of the requests sent to Server A contained Server B's cookie
        val serverARequests = requests.filter { it.url.contains("10.0.2.2:8000") }
        assertTrue(serverARequests.none { it.headers["Cookie"] == "session=server-b-cookie" })
    }

    // MARK: - Calendar months (#198)

    @Test
    fun loadCalendarAsksForTheMonthAndKeepsOnlyItsOwnDays() = runTest {
        val transport = FakeLocalTransport().apply {
            // The desktop always hands back whole weeks: the 27th belongs to
            // April and the 1st of June to June. Neither may end up in the
            // May snapshot; the grid, not the cache, draws adjacent-month
            // cells from their own months' data.
            apiCalendarResponse = { url ->
                LocalResponse(
                    status = 200,
                    body = calendarBody(
                        listOf(
                            "2026-04-27" to false,
                            "2026-05-04" to true,
                            "2026-05-31" to true,
                            "2026-06-01" to false,
                        ),
                    ).toByteArray(Charsets.UTF_8),
                    url = url,
                )
            }
        }
        val creds = LocalCredentials("http://10.0.2.2:8000", "token")
        val client = LocalClient(credentialsProvider = { creds }, transport = transport, isDebug = true)

        val snapshot = client.load(CloudRoute.Calendar, CalendarMonth(2026, 5))

        val request = transport.requests.last { it.url.contains("/api/calendar") }
        assertTrue(request.url.contains("year=2026"))
        assertTrue(request.url.contains("month=5"))
        assertEquals(
            listOf("calendar-2026-05-04", "calendar-2026-05-31"),
            snapshot.items.map { it.id },
        )
    }

    @Test
    fun visitedMonthsAccumulateSoBacktrackingNeedsNoRefetch() = runTest {
        val transport = FakeLocalTransport().apply {
            apiCalendarResponse = { url ->
                val body = if (url.contains("month=5")) {
                    calendarBody(listOf("2026-05-04" to true, "2026-05-11" to true))
                } else {
                    calendarBody(listOf("2026-06-01" to true))
                }
                LocalResponse(status = 200, body = body.toByteArray(Charsets.UTF_8), url = url)
            }
        }
        val creds = LocalCredentials("http://10.0.2.2:8000", "token")
        val client = LocalClient(credentialsProvider = { creds }, transport = transport, isDebug = true)

        client.load(CloudRoute.Calendar, CalendarMonth(2026, 5))
        client.load(CloudRoute.Calendar, CalendarMonth(2026, 6))

        val may = client.cached(CloudRoute.Calendar, CalendarMonth(2026, 5))
        assertNotNull("May survives the visit to June", may)
        assertEquals(
            listOf("calendar-2026-05-04", "calendar-2026-05-11"),
            may!!.items.map { it.id },
        )
        val june = client.cached(CloudRoute.Calendar, CalendarMonth(2026, 6))
        assertEquals(listOf("calendar-2026-06-01"), june!!.items.map { it.id })
        assertNull(client.cached(CloudRoute.Calendar, CalendarMonth(2026, 4)))
    }

    @Test
    fun resetDropsEveryCachedMonth() = runTest {
        val transport = FakeLocalTransport().apply {
            apiCalendarResponse = { url ->
                LocalResponse(
                    status = 200,
                    body = calendarBody(listOf("2026-05-04" to true)).toByteArray(Charsets.UTF_8),
                    url = url,
                )
            }
        }
        val creds = LocalCredentials("http://10.0.2.2:8000", "token")
        val client = LocalClient(credentialsProvider = { creds }, transport = transport, isDebug = true)

        client.load(CloudRoute.Calendar, CalendarMonth(2026, 5))
        assertNotNull(client.cached(CloudRoute.Calendar, CalendarMonth(2026, 5)))

        client.reset()
        assertNull(client.cached(CloudRoute.Calendar, CalendarMonth(2026, 5)))
    }

    @Test
    fun aMonthlessCalendarReadServesTheClockMonth() = runTest {
        // 2026-05-17T12:00:00Z: mid-month, so no zone offset can move it out
        // of May; the clock-injected client must ask for May.
        val mayEpoch = java.time.Instant.parse("2026-05-17T12:00:00Z").toEpochMilli()
        val transport = FakeLocalTransport()
        val creds = LocalCredentials("http://10.0.2.2:8000", "token")
        val client = LocalClient(
            credentialsProvider = { creds },
            transport = transport,
            isDebug = true,
            clock = { mayEpoch },
        )

        client.load(CloudRoute.Calendar)
        val request = transport.requests.last { it.url.contains("/api/calendar") }
        assertTrue(request.url.contains("year=2026"))
        assertTrue(request.url.contains("month=5"))
    }

    @Test
    fun oneReadDoesNotEvictAnotherRoutesCache() = runTest {
        // The calendar screen reads the dashboard for the FTP and then asks
        // what is cached for the activities it read moments before. With one
        // cache slot shared by every route, that question answered "nothing":
        // the next month's cache-first paint had no linked-ride summaries and
        // the day cells flickered their counts off and back on. iOS's
        // LocalBackend keeps a collection per route, so this does too.
        val transport = FakeLocalTransport().apply {
            apiActivitiesResponse = LocalResponse(
                status = 200,
                body = "[{\"id\": 7, \"name\": \"Ride\", \"duration_s\": 3600}]".toByteArray(Charsets.UTF_8),
                url = "http://10.0.2.2:8000/api/activities",
            )
        }
        val creds = LocalCredentials("http://10.0.2.2:8000", "token")
        val client = LocalClient(credentialsProvider = { creds }, transport = transport, isDebug = true)

        client.load(CloudRoute.Activities)
        client.load(CloudRoute.Dashboard)

        val activities = client.cached(CloudRoute.Activities)
        assertNotNull("the activities outlive the dashboard read", activities)
        assertEquals(1, activities!!.items.size)
        assertNotNull(client.cached(CloudRoute.Dashboard))
    }

    @Test
    fun aCalendarReadThatOutlivesAResetIsNotStored() = runTest {
        // A re-pair, a sign-out or a removal bumps the identity while a month
        // read is in flight. The desktop's answer belongs to the pairing that
        // has gone: the caller drops it, and it must not reach the accumulated
        // calendar either, where it would sit and reappear on every later
        // month visit under the new credential.
        lateinit var client: LocalClient
        val transport = FakeLocalTransport().apply {
            apiCalendarResponse = { url ->
                LocalResponse(
                    status = 200,
                    body = calendarBody(listOf("2026-05-04" to true)).toByteArray(Charsets.UTF_8),
                    url = url,
                )
            }
            onCalendarRequest = { client.reset() }
        }
        val creds = LocalCredentials("http://10.0.2.2:8000", "token")
        client = LocalClient(credentialsProvider = { creds }, transport = transport, isDebug = true)

        val read = client.load(CloudRoute.Calendar, CalendarMonth(2026, 5))
        assertEquals("the caller still gets its answer to discard", 1, read.items.size)
        assertNull(
            "the departed pairing's rows never enter the new one's cache",
            client.cached(CloudRoute.Calendar, CalendarMonth(2026, 5)),
        )
    }

    // MARK: - Review #590 (M26 + H23)

    @Test
    fun parallelColdReadsShareOneAuthentication() = runTest {
        val mintCalls = AtomicInteger(0)
        val firstMintEntered = CompletableDeferred<Unit>()
        val releaseMint = CompletableDeferred<Unit>()
        val transport = object : LocalTransport {
            override suspend fun send(request: LocalRequest): LocalResponse {
                return when {
                    request.url.endsWith("/api/connector/session") -> {
                        if (mintCalls.incrementAndGet() == 1) {
                            firstMintEntered.complete(Unit)
                            releaseMint.await()
                        }
                        LocalResponse(200, """{"ticket":"t1"}""".toByteArray(), request.url)
                    }
                    request.url.contains("/connector/session") -> LocalResponse(
                        status = 303,
                        body = ByteArray(0),
                        url = request.url,
                        headers = mapOf(
                            "Set-Cookie" to listOf("wattracker_session=shared-cookie; Path=/; HttpOnly"),
                            "Location" to listOf("/"),
                        ),
                    )
                    request.url.endsWith("/api/state") -> LocalResponse(200, "{}".toByteArray(), request.url)
                    request.url.endsWith("/api/curve") -> LocalResponse(200, "{}".toByteArray(), request.url)
                    else -> LocalResponse(200, "[]".toByteArray(), request.url)
                }
            }
        }
        val creds = LocalCredentials("http://10.0.2.2:8000", "tok")
        val client = LocalClient(credentialsProvider = { creds }, transport = transport, isDebug = true)

        val first = async { client.load(CloudRoute.Profile) }
        firstMintEntered.await()
        val second = async { client.load(CloudRoute.Curve) }
        releaseMint.complete(Unit)

        awaitAll(first, second)
        assertEquals(1, mintCalls.get())
    }

    @Test
    fun delayedOld401AroundRePairDoesNotWipeOrMarkNewPairingRemoved() = runTest {
        var stored: LocalCredentials? = LocalCredentials("http://10.0.2.2:8000", "old-token")
        var revokedCalled = false
        val oldReadStarted = CompletableDeferred<Unit>()
        val releaseOld401 = CompletableDeferred<Unit>()

        val transport = object : LocalTransport {
            override suspend fun send(request: LocalRequest): LocalResponse {
                return when {
                    request.url.endsWith("/api/state") && request.headers["Cookie"] == "wattracker_session=old-cookie" -> {
                        oldReadStarted.complete(Unit)
                        releaseOld401.await()
                        LocalResponse(401, ByteArray(0), request.url)
                    }
                    request.url.endsWith("/api/connector/session") && request.headers["Authorization"] == "Bearer old-token" ->
                        LocalResponse(401, ByteArray(0), request.url)
                    request.url.endsWith("/api/connector/session") && request.headers["Authorization"] == "Bearer new-token" ->
                        LocalResponse(200, """{"ticket":"new-t"}""".toByteArray(), request.url)
                    request.url.contains("/connector/session?token=new-t") -> LocalResponse(
                        status = 303,
                        body = ByteArray(0),
                        url = request.url,
                        headers = mapOf(
                            "Set-Cookie" to listOf("wattracker_session=new-cookie; Path=/; HttpOnly"),
                            "Location" to listOf("/"),
                        ),
                    )
                    request.url.endsWith("/api/state") && request.headers["Cookie"] == "wattracker_session=new-cookie" ->
                        LocalResponse(200, """{"ftp":280}""".toByteArray(), request.url)
                    else -> LocalResponse(500, ByteArray(0), request.url)
                }
            }
        }

        val client = LocalClient(
            credentialsProvider = { stored },
            onRevoked = {
                revokedCalled = true
                stored = null
            },
            transport = transport,
            isDebug = true,
        )
        client.setSessionCookieForTesting("wattracker_session=old-cookie", "http://10.0.2.2:8000")

        val oldRead = async {
            runCatching { client.load(CloudRoute.Profile) }
        }
        oldReadStarted.await()

        // Re-pair while old read is suspended before returning 401.
        client.pair("http://10.0.2.2:8000", "new-token") { stored = it }
        releaseOld401.complete(Unit)

        val oldResult = oldRead.await()
        assertTrue(oldResult.exceptionOrNull() is LocalClientException.Unauthorized)
        assertFalse(revokedCalled)
        assertEquals("new-token", stored?.token)
        assertEquals(CloudSession.DeviceState.paired, client.deviceState)

        // New pairing's session cookie is still intact and usable.
        client.load(CloudRoute.Profile)
    }

    @Test
    fun delayed401AfterNullCredentialDoesNotTriggerRevocation() = runTest {
        var stored: LocalCredentials? = LocalCredentials("http://10.0.2.2:8000", "old-token")
        var revokedCalled = false
        val transport = object : LocalTransport {
            override suspend fun send(request: LocalRequest): LocalResponse {
                // Credential is already cleared before the 401 arrives.
                stored = null
                return LocalResponse(401, ByteArray(0), request.url)
            }
        }
        val client = LocalClient(
            credentialsProvider = { stored },
            onRevoked = { revokedCalled = true },
            transport = transport,
            isDebug = true,
        )
        client.setSessionCookieForTesting("wattracker_session=old-cookie", "http://10.0.2.2:8000")

        try {
            client.load(CloudRoute.Profile)
            fail("Expected Unauthorized")
        } catch (_: LocalClientException.Unauthorized) {
            // expected
        }
        assertFalse(revokedCalled)
        assertEquals(CloudSession.DeviceState.unpaired, client.deviceState)
    }

    @Test
    fun authenticatePicksWattrackerSessionWhenProxySetsCookieFirst() = runTest {
        val transport = FakeLocalTransport().apply {
            redeemResponse = LocalResponse(
                status = 303,
                body = ByteArray(0),
                url = "http://10.0.2.2:8000/connector/session?token=test-ticket-123",
                headers = mapOf(
                    "Set-Cookie" to listOf(
                        "proxy_affinity=edge-1; Path=/",
                        "wattracker_session=real-session-token; Path=/; HttpOnly",
                    ),
                    "Location" to listOf("/"),
                ),
            )
        }
        val creds = LocalCredentials("http://10.0.2.2:8000", "tok")
        val client = LocalClient(credentialsProvider = { creds }, transport = transport, isDebug = true)

        val cookie = client.authenticate()
        assertEquals("wattracker_session=real-session-token", cookie)
    }

    @Test
    fun activityDetailAndStreamsShareSingleRideFetch() = runTest {
        val rideFetches = AtomicInteger(0)
        val firstFetchEntered = CompletableDeferred<Unit>()
        val releaseFetch = CompletableDeferred<Unit>()
        val body = """{"id":42,"title":"Tempo","streams":{"t":[0,1],"power":[200,210]}}""".toByteArray()
        val transport = object : LocalTransport {
            override suspend fun send(request: LocalRequest): LocalResponse {
                return when {
                    request.url.endsWith("/api/activity/42") -> {
                        if (rideFetches.incrementAndGet() == 1) {
                            firstFetchEntered.complete(Unit)
                            releaseFetch.await()
                        }
                        LocalResponse(200, body, request.url)
                    }
                    else -> LocalResponse(404, ByteArray(0), request.url)
                }
            }
        }
        val creds = LocalCredentials("http://10.0.2.2:8000", "tok")
        val client = LocalClient(credentialsProvider = { creds }, transport = transport, isDebug = true)
        client.setSessionCookieForTesting("wattracker_session=c1", "http://10.0.2.2:8000")

        val detailJob = async { client.activityDetail(42) }
        firstFetchEntered.await()
        val streamsJob = async { client.activityStreams(42) }
        releaseFetch.complete(Unit)

        val detail = detailJob.await()
        val streams = streamsJob.await()
        assertEquals(1, rideFetches.get())
        assertEquals(42.0, detail.id)
        assertEquals(listOf(200.0, 210.0), streams.streams.power)
    }

    @OptIn(ExperimentalCoroutinesApi::class)
    @Test
    fun pullToRefreshWhileFirstRideFetchIsSuspendedRetriesAndSucceeds() = runTest(UnconfinedTestDispatcher()) {
        val rideFetches = AtomicInteger(0)
        val firstFetchEntered = CompletableDeferred<Unit>()
        val firstFetchHold = CompletableDeferred<Unit>()
        val allowFirstUnwind = CompletableDeferred<Unit>()
        val refreshedBody =
            """{"id":42,"avg_power":225,"streams":{"t":[0,1],"power":[220,230]}}""".toByteArray()

        val transport = object : LocalTransport {
            override suspend fun send(request: LocalRequest): LocalResponse {
                if (!request.url.endsWith("/api/activity/42")) {
                    return LocalResponse(404, ByteArray(0), request.url)
                }
                val attempt = rideFetches.incrementAndGet()
                if (attempt == 1) {
                    firstFetchEntered.complete(Unit)
                    try {
                        firstFetchHold.await()
                    } finally {
                        // Hold unwind until pull-to-refresh has joined the first
                        // fetch, matching a cancelled load still registered in
                        // activityInFlight.
                        withContext(NonCancellable) {
                            allowFirstUnwind.await()
                        }
                    }
                }
                return LocalResponse(200, refreshedBody, request.url)
            }
        }

        val creds = LocalCredentials("http://10.0.2.2:8000", "tok")
        val client = LocalClient(credentialsProvider = { creds }, transport = transport, isDebug = true)
        client.setSessionCookieForTesting("wattracker_session=c1", "http://10.0.2.2:8000")

        val vmScope = CoroutineScope(SupervisorJob(coroutineContext[Job]) + UnconfinedTestDispatcher())
        val vm = RideDetailViewModel(client, coroutineScope = vmScope)

        // Start initial load; its fetch suspends in transport.
        vm.load(42)
        firstFetchEntered.await()

        // Pull-to-refresh cancels load #1 while its fetch is still registered
        // in activityInFlight and joins it before it unwinds.
        vm.load(42, userInitiated = true)
        assertEquals("refresh joined the still-registered first fetch before unwind", 1, rideFetches.get())

        // Let the cancelled first fetch unwind; the active refresh waiters must
        // retry and share a single fresh fetch instead of dying with CancellationException.
        allowFirstUnwind.complete(Unit)

        val state = vm.uiState.value
        assertEquals(2, rideFetches.get())
        assertFalse(state.isLoading)
        assertFalse(state.isRefreshing)
        assertNull(state.detailError)
        assertNull(state.streamsError)
        assertEquals(42.0, state.detail?.id)
        assertEquals(225.0, state.detail?.avgPower)
        assertEquals(listOf(220.0, 230.0), state.streams?.streams?.power)

        vmScope.cancel()
    }

    @Test
    fun httpLocalTransportAcceptsExactCapAndRejectsValidJsonJustAboveCap() = runBlocking(Dispatchers.IO) {
        val cap = 512
        val exactJson = """{"pad":"${"a".repeat(cap - 10)}"}"""
        val justAboveJson = """{"pad":"${"a".repeat(cap - 9)}"}"""
        assertEquals(cap, exactJson.toByteArray(Charsets.UTF_8).size)
        assertEquals(cap + 1, justAboveJson.toByteArray(Charsets.UTF_8).size)

        val server = ServerSocket(0, 2, InetAddress.getLoopbackAddress())
        val port = server.localPort
        val worker = Thread {
            runCatching {
                repeat(2) {
                    server.accept().use { sock ->
                        val reader = BufferedReader(InputStreamReader(sock.getInputStream()))
                        val requestLine = reader.readLine() ?: return@use
                        while (true) {
                            val line = reader.readLine() ?: break
                            if (line.isEmpty()) break
                        }
                        val payload = if (requestLine.contains("/exact")) exactJson else justAboveJson
                        val bytes = payload.toByteArray(Charsets.UTF_8)
                        val resp = "HTTP/1.1 200 OK\r\nContent-Length: ${bytes.size}\r\nConnection: close\r\n\r\n"
                        sock.getOutputStream().write(resp.toByteArray(Charsets.UTF_8))
                        sock.getOutputStream().write(bytes)
                        sock.getOutputStream().flush()
                    }
                }
            }
        }.apply { start() }

        try {
            val transport = HttpLocalTransport(maxResponseBytes = cap)

            val exactResp = transport.send(LocalRequest("GET", "http://127.0.0.1:$port/exact"))
            assertEquals(200, exactResp.status)
            assertEquals(cap, exactResp.body.size)
            assertTrue(JsonValue.parse(exactResp.body.toString(Charsets.UTF_8)) is JsonValue.Object)

            try {
                transport.send(LocalRequest("GET", "http://127.0.0.1:$port/just-above"))
                fail("Expected LocalResponseTooLargeException for valid JSON 1 byte above cap")
            } catch (e: LocalResponseTooLargeException) {
                assertEquals(cap, e.limitBytes)
            }
        } finally {
            server.close()
            worker.join(2000)
        }
    }

    @Test
    fun loadActivitiesPaginatesValidHistoryJustAboveResponseCap() = runBlocking(Dispatchers.IO) {
        // Build a valid /api/activities history whose combined JSON is just
        // above the transport cap (cap = 512 bytes, full array ~550 bytes).
        val allActivities = (1..10).map { i ->
            """{"id":$i,"filename":"ride_$i.fit","duration_s":3600}"""
        }
        val fullJson = "[${allActivities.joinToString(",")}]"
        val cap = fullJson.toByteArray(Charsets.UTF_8).size - 1
        assertTrue("full history must exceed cap by 1 byte", fullJson.toByteArray(Charsets.UTF_8).size == cap + 1)

        val seenQueries = mutableListOf<String>()
        val server = ServerSocket(0, 16, InetAddress.getLoopbackAddress())
        val port = server.localPort
        val worker = Thread {
            while (!server.isClosed) {
                val sock = try {
                    server.accept()
                } catch (_: IOException) {
                    break
                }
                sock.use {
                    val reader = BufferedReader(InputStreamReader(it.getInputStream()))
                    val requestLine = reader.readLine() ?: return@use
                    while (true) {
                        val line = reader.readLine() ?: break
                        if (line.isEmpty()) break
                    }
                    val target = requestLine.split(" ").getOrNull(1) ?: "/"
                    val query = URI("http://localhost$target").rawQuery
                    synchronized(seenQueries) { seenQueries.add(target) }
                    val params = query?.split("&")?.associate { part ->
                        val kv = part.split("=", limit = 2)
                        kv[0] to (kv.getOrNull(1) ?: "")
                    } ?: emptyMap()
                    val limit = params["limit"]?.toIntOrNull()
                    val offset = params["offset"]?.toIntOrNull() ?: 0
                    val slice = if (limit != null) {
                        allActivities.drop(offset).take(limit)
                    } else {
                        allActivities
                    }
                    val payload = "[${slice.joinToString(",")}]".toByteArray(Charsets.UTF_8)
                    val pagedHeader = if (limit != null) "X-Activities-Paged: 1\r\n" else ""
                    val header = "HTTP/1.1 200 OK\r\nContent-Length: ${payload.size}\r\n${pagedHeader}Connection: close\r\n\r\n"
                    it.getOutputStream().write(header.toByteArray(Charsets.UTF_8))
                    it.getOutputStream().write(payload)
                    it.getOutputStream().flush()
                }
            }
        }.apply { start() }

        try {
            val transport = HttpLocalTransport(maxResponseBytes = cap)

            // Unpaginated request for the full history fails explicitly at cap + 1.
            try {
                transport.send(LocalRequest("GET", "http://127.0.0.1:$port/api/activities"))
                fail("Expected LocalResponseTooLargeException on unpaginated response 1 byte above cap")
            } catch (e: LocalResponseTooLargeException) {
                assertEquals(cap, e.limitBytes)
            }

            // Paginated load with bounded page size reads every ride without overflow.
            val creds = LocalCredentials("http://127.0.0.1:$port", "tok")
            val pagedClient = LocalClient(
                credentialsProvider = { creds },
                transport = transport,
                isDebug = true,
                activitiesPageSize = 4,
            )
            pagedClient.setSessionCookieForTesting("wattracker_session=c1", "http://127.0.0.1:$port")
            val snapshot = pagedClient.load(CloudRoute.Activities)
            val ids = snapshot.items.map { (it.payload as CloudPayload.Activity).value.id?.toInt() }
            assertEquals((1..10).toList(), ids)

            // Even with the default 500-item page size, a server-paged overflow
            // halves the page size and still reads the full history cleanly.
            val adaptiveClient = LocalClient(
                credentialsProvider = { creds },
                transport = transport,
                isDebug = true,
            )
            adaptiveClient.setSessionCookieForTesting("wattracker_session=c1", "http://127.0.0.1:$port")
            val adaptiveSnapshot = adaptiveClient.load(CloudRoute.Activities)
            val adaptiveIds = adaptiveSnapshot.items.map { (it.payload as CloudPayload.Activity).value.id?.toInt() }
            assertEquals((1..10).toList(), adaptiveIds)
        } finally {
            server.close()
            worker.join(2000)
        }
    }

    @Test
    fun loadActivitiesTerminatesCleanlyAgainstOlderServerThatIgnoresPagination() = runTest {
        val requests = AtomicInteger(0)
        val body = """[{"id":1,"duration_s":1000},{"id":2,"duration_s":2000}]""".toByteArray(Charsets.UTF_8)
        val transport = object : LocalTransport {
            override suspend fun send(request: LocalRequest): LocalResponse {
                requests.incrementAndGet()
                return LocalResponse(200, body, request.url)
            }
        }
        val creds = LocalCredentials("http://10.0.2.2:8000", "tok")
        val client = LocalClient(
            credentialsProvider = { creds },
            transport = transport,
            isDebug = true,
            activitiesPageSize = 2,
        )
        client.setSessionCookieForTesting("wattracker_session=c1", "http://10.0.2.2:8000")

        val snapshot = client.load(CloudRoute.Activities)
        val ids = snapshot.items.map { (it.payload as CloudPayload.Activity).value.id?.toInt() }
        assertEquals(listOf(1, 2), ids)
        assertEquals("repeat page with no new ids stops pagination", 2, requests.get())
    }

    @Test
    fun httpLocalTransportCutsOffEndlessTricklingBodyAtDeadline() = runBlocking(Dispatchers.IO) {
        val server = ServerSocket(0, 1, InetAddress.getLoopbackAddress())
        val port = server.localPort
        val worker = Thread {
            runCatching {
                server.accept().use { sock ->
                    val reader = BufferedReader(InputStreamReader(sock.getInputStream()))
                    while (true) {
                        val line = reader.readLine() ?: break
                        if (line.isEmpty()) break
                    }
                    val out = sock.getOutputStream()
                    out.write("HTTP/1.1 200 OK\r\nConnection: close\r\n\r\n".toByteArray(Charsets.UTF_8))
                    out.flush()
                    repeat(200) {
                        out.write("x".toByteArray(Charsets.UTF_8))
                        out.flush()
                        Thread.sleep(25)
                    }
                }
            }
        }.apply { start() }

        try {
            val transport = HttpLocalTransport(
                connectTimeoutMs = 2_000,
                readTimeoutMs = 2_000,
                requestDeadlineMs = 80L,
            )
            try {
                transport.send(LocalRequest("GET", "http://127.0.0.1:$port/endless"))
                fail("Expected SocketTimeoutException")
            } catch (_: SocketTimeoutException) {
                // expected
            }
        } finally {
            server.close()
            worker.join(2000)
        }
    }

    @Test
    fun httpLocalTransportWrapsUnexpectedExceptionsWithFixedMessage() = runBlocking(Dispatchers.IO) {
        val transport = HttpLocalTransport()
        try {
            transport.send(LocalRequest("GET", "http://127.0.0.1:99999/connector/session?token=SECRET_TICKET"))
            fail("Expected IOException")
        } catch (e: IOException) {
            assertEquals("Local transport error", e.message)
            assertFalse(e.message.orEmpty().contains("SECRET_TICKET"))
        }
    }
}
