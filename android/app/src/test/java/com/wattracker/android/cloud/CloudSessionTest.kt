package com.wattracker.android.cloud

import com.wattracker.android.json.JsonValue
import com.wattracker.android.json.toJson
import kotlinx.coroutines.CompletableDeferred
import kotlinx.coroutines.Job
import kotlinx.coroutines.async
import kotlinx.coroutines.awaitAll
import kotlinx.coroutines.delay
import kotlinx.coroutines.launch
import kotlinx.coroutines.test.runTest
import kotlin.time.Duration.Companion.milliseconds
import org.junit.Assert.assertEquals
import org.junit.Assert.assertFalse
import org.junit.Assert.assertNotNull
import org.junit.Assert.assertNull
import org.junit.Assert.assertTrue
import org.junit.Assert.fail
import org.junit.Before
import org.junit.Test
import java.io.EOFException
import java.io.IOException
import java.net.ConnectException
import java.net.SocketException
import java.net.SocketTimeoutException
import java.security.KeyPairGenerator
import java.security.spec.ECGenParameterSpec
import javax.net.ssl.SSLException

/**
 * The state machine against scripted responses, no network.
 *
 * These are the tests #194 lives or dies on: that a single 404 (a deployment
 * mid-restart) does not unpair a working device, that two do, that a skewed
 * clock is never mistaken for revocation, that offline reads fall back to
 * last-known data instead of an error, and that five readers share one
 * refresh. The session is a set of suspend functions, so each case runs in
 * [runTest].
 */
class CloudSessionTest {

    private val signingNamespace = "ab".repeat(32)

    private val paired = PairedDevice(
        credentialId = "cred-1",
        signingNamespace = signingNamespace,
        subscriptionKey = "sub-1",
        capabilities = listOf("read"),
    )

    private lateinit var signer: DeviceSigner
    private var nowMillis = 1_700_000_000_000L

    private lateinit var store: InMemoryDeviceCredentialStore
    private lateinit var cache: InMemorySnapshotCache
    private lateinit var transport: FakeTransport
    private lateinit var removalGate: InMemoryRemovalGate
    private lateinit var session: CloudSession

    @Before
    fun setUp() {
        val keyPair = KeyPairGenerator.getInstance("EC").apply {
            initialize(ECGenParameterSpec("secp256r1"))
        }.generateKeyPair()
        signer = KeyPairSigner(keyPair, hardwareBacked = false)
    }

    private fun makeSession(
        prePaired: PairedDevice? = null,
        sleep: suspend (Long) -> Unit = { delay(it.milliseconds) },
        responder: suspend (CloudRequest) -> CloudResponse,
    ) {
        // The session reads the store exactly once, in init -- so the credential
        // must already be there for a paired session, the way a prior launch
        // would have left it.
        val credentialStore = InMemoryDeviceCredentialStore()
        if (prePaired != null) credentialStore.save(prePaired)
        store = credentialStore
        cache = InMemorySnapshotCache({ nowMillis })
        transport = FakeTransport(responder)
        removalGate = InMemoryRemovalGate()
        val client = CloudClient("http", "host", signer, transport) { nowMillis / 1000 }
        session = CloudSession(
            client = client,
            credentials = credentialStore,
            cache = cache,
            removalGate = removalGate,
            clock = { nowMillis },
            random = { 0.5 },
            sleep = sleep,
        )
    }

    private fun makePairedSession(
        sleep: suspend (Long) -> Unit = { delay(it.milliseconds) },
        responder: suspend (CloudRequest) -> CloudResponse,
    ) {
        makeSession(prePaired = paired, responder = responder, sleep = sleep)
    }

    // MARK: - Pairing

    @Test
    fun pairingMintsATokenAndClearsAnyPriorScope() = runTest {
        makeSession { request ->
            if (request.url.endsWith("/devices/pair")) {
                CloudResponse(200, pairingJson().toByteArray(), null, nowMillis)
            } else {
                throw AssertionError("unexpected request ${request.url}")
            }
        }
        // A prior launch stored it under its own fresh identity (a restart
        // starts at generation 0); a seed above the session's identity would
        // make the session's own later writes refused, not a prior launch.
        cache.store(listOf(profileItem(9)), 9, CloudRoute.Dashboard, full = true, generation = 0)
        val device = session.pair("THE-CODE", "bike phone")
        assertEquals("cred-1", device.credentialId)
        assertEquals(CloudSession.DeviceState.paired, session.deviceState)
        // A new identity starts from nothing: the prior scope's checkpoint is gone.
        assertNull(cache.load(CloudRoute.Dashboard))
    }

    @Test
    fun pairingClearsPendingRemovalGate() = runTest {
        makeSession { request ->
            if (request.url.endsWith("/devices/pair")) {
                CloudResponse(200, pairingJson().toByteArray(), null, nowMillis)
            } else {
                throw AssertionError("unexpected request ${request.url}")
            }
        }
        removalGate.markPending()
        assertTrue(removalGate.isPending())
        session.pair("THE-CODE", "bike phone")
        assertFalse(removalGate.isPending())
    }

    @Test
    fun pairingWithZeroExpiresInUsesDefaultLifetime() = runTest {
        makeSession { request ->
            if (request.url.endsWith("/devices/pair")) {
                CloudResponse(200, pairingJson(expiresIn = 0.0).toByteArray(), null, nowMillis)
            } else {
                throw AssertionError("unexpected request ${request.url}")
            }
        }
        session.pair("THE-CODE", "bike phone")
        assertEquals(CloudSession.DeviceState.paired, session.deviceState)
    }

    @Test
    fun aFailedDataReadAfterSuccessfulRefreshDoesNotUpdateLastSuccess() = runTest {
        makePairedSession { request ->
            when {
                request.url.contains("/context/refresh") ->
                    CloudResponse(200, refreshJson("ctx-1", 300.0).toByteArray(), null, nowMillis)
                request.url.contains("/context/dashboard") ->
                    CloudResponse(500, "error".toByteArray(), null, null)
                else -> throw AssertionError("unexpected ${request.url}")
            }
        }
        assertNull(session.lastSuccess)
        try {
            session.load(CloudRoute.Dashboard)
        } catch (_: Exception) {}
        assertNull("lastSuccess must remain null if data read failed", session.lastSuccess)
    }

    // MARK: - Reads

    @Test
    fun aColdStartReadsThroughARefresh() = runTest {
        makePairedSession { request ->
            when {
                request.url.contains("/context/refresh") ->
                    CloudResponse(200, refreshJson("ctx-1", 300.0).toByteArray(), null, nowMillis)
                request.url.contains("/context/dashboard") ->
                    CloudResponse(200, collectionJson(listOf(profileItem(1)), 1, null).toByteArray(), null, null)
                else -> throw AssertionError("unexpected ${request.url}")
            }
        }
        val snapshot = session.load(CloudRoute.Dashboard)
        assertEquals(CloudSnapshot.Source.network, snapshot.source)
        assertEquals(1, snapshot.revision)
        assertEquals(1, snapshot.items.size)
        // The read stored the reconciled collection as the new checkpoint.
        assertEquals(1, cache.load(CloudRoute.Dashboard)?.revision)
    }

    @Test
    fun aFailedReadServesLastKnownData() = runTest {
        makePairedSession { request ->
            when {
                request.url.contains("/context/refresh") ->
                    CloudResponse(200, refreshJson("ctx-1", 300.0).toByteArray(), null, nowMillis)
                request.url.contains("/context/dashboard") ->
                    CloudResponse(500, ByteArray(0), null, null)
                else -> throw AssertionError("unexpected ${request.url}")
            }
        }
        // A prior launch stored it under its own fresh identity (a restart
        // starts at generation 0).
        cache.store(listOf(profileItem(7)), 7, CloudRoute.Dashboard, full = true, generation = 0)
        val snapshot = session.load(CloudRoute.Dashboard)
        assertEquals(CloudSnapshot.Source.cache, snapshot.source)
        assertEquals(7, snapshot.revision)
    }

    @Test
    fun aFailedReadWithNoCacheThrows() = runTest {
        makePairedSession { request ->
            if (request.url.contains("/context/refresh")) {
                CloudResponse(200, refreshJson("ctx-1", 300.0).toByteArray(), null, nowMillis)
            } else {
                CloudResponse(500, ByteArray(0), null, null)
            }
        }
        expectFailure<CloudSession.Failure.Server> { session.load(CloudRoute.Dashboard) }
    }

    @Test
    fun aTransportErrorIsOfflineAndServesTheCache() = runTest {
        makePairedSession { request ->
            if (request.url.contains("/context/refresh")) {
                throw IOException("no route to host")
            }
            CloudResponse(200, ByteArray(0), null, nowMillis)
        }
        // A prior launch stored it under its own fresh identity (a restart
        // starts at generation 0).
        cache.store(listOf(profileItem(4)), 4, CloudRoute.Curve, full = true, generation = 0)
        val snapshot = session.load(CloudRoute.Curve)
        assertEquals(CloudSnapshot.Source.cache, snapshot.source)
        // And it did not move the device toward removal.
        assertEquals(CloudSession.DeviceState.paired, session.deviceState)
    }

    @Test
    fun aRead404IsRetriedOnceAgainstAFreshContext() = runTest {
        var firstCollectionServed = false
        var refreshCount = 0
        makePairedSession { request ->
            when {
                request.url.contains("/context/refresh") -> {
                    refreshCount += 1
                    CloudResponse(200, refreshJson("ctx-$refreshCount", 300.0).toByteArray(), null, nowMillis)
                }
                request.url.contains("/context/volume") ->
                    if (!firstCollectionServed) {
                        firstCollectionServed = true
                        CloudResponse(404, ByteArray(0), null, nowMillis)
                    } else {
                        CloudResponse(200, collectionJson(listOf(profileItem(2)), 2, null).toByteArray(), null, null)
                    }
                else -> throw AssertionError("unexpected ${request.url}")
            }
        }
        val snapshot = session.load(CloudRoute.Volume)
        assertEquals(CloudSnapshot.Source.network, snapshot.source)
        assertEquals(1, snapshot.items.size)
        // Two refreshes: the cold-start mint, then the forced refresh the read
        // 404 demanded. That second refresh is the retry against a fresh context.
        assertEquals(2, refreshCount)
    }

    @Test
    fun fiveConcurrentReadersShareOneRefresh() = runTest {
        var refreshCount = 0
        makePairedSession { request ->
            when {
                request.url.contains("/context/refresh") -> {
                    refreshCount += 1
                    delay(10) // hold the refresh in flight so the others join it
                    CloudResponse(200, refreshJson("ctx-1", 300.0).toByteArray(), null, nowMillis)
                }
                request.url.contains("/context/dashboard") ->
                    CloudResponse(200, collectionJson(listOf(profileItem(1)), 1, null).toByteArray(), null, null)
                else -> throw AssertionError("unexpected ${request.url}")
            }
        }
        val jobs = (1..5).map { async { session.load(CloudRoute.Dashboard) } }
        val results = jobs.awaitAll()
        assertEquals(5, results.size)
        assertTrue(results.all { it.source == CloudSnapshot.Source.network })
        // One refresh served all five; the rest awaited the same deferred.
        assertEquals(1, refreshCount)
    }

    // MARK: - Removal: the sharpest decision

    @Test
    fun aSingle404DoesNotRemoveTheDevice() = runTest {
        makePairedSession { request ->
            if (request.url.contains("/context/refresh")) {
                // An in-sync 404: the server clock matches, so this is a real
                // rejection, not skew.
                CloudResponse(404, ByteArray(0), null, nowMillis)
            } else {
                CloudResponse(200, ByteArray(0), null, nowMillis)
            }
        }
        expectFailure<CloudSession.Failure.Server> { session.load(CloudRoute.Dashboard) }
        assertEquals(CloudSession.DeviceState.paired, session.deviceState)
        assertNotNull(store.load())
    }

    @Test
    fun twoInSync404sRemoveTheDeviceAndWipeEverything() = runTest {
        makePairedSession { request ->
            if (request.url.contains("/context/refresh")) {
                CloudResponse(404, ByteArray(0), null, nowMillis)
            } else {
                CloudResponse(200, ByteArray(0), null, nowMillis)
            }
        }
        // First strike.
        expectFailure<CloudSession.Failure.Server> { session.load(CloudRoute.Dashboard) }
        assertEquals(CloudSession.DeviceState.paired, session.deviceState)
        // Cross the backoff gate, then the second strike.
        nowMillis += 120_000
        expectFailure<CloudSession.Failure.DeviceRemoved> { session.load(CloudRoute.Dashboard) }
        assertEquals(CloudSession.DeviceState.removed, session.deviceState)
        assertNull(store.load())
        assertNull(cache.load(CloudRoute.Dashboard))
    }

    @Test
    fun removeDeviceWipesTheCredentialAndTheCache() = runTest {
        makePairedSession { request ->
            when {
                request.url.contains("/revoke") ->
                    CloudResponse(200, """{"revoked":true}""".toByteArray(), null, nowMillis)
                else -> throw AssertionError("unexpected ${request.url}")
            }
        }
        // A little rider data, so the wipe is observable on the cache. A prior
        // launch stored it under its own fresh identity (a restart starts at
        // generation 0).
        cache.store(listOf(profileItem(3)), 3, CloudRoute.Dashboard, full = true, generation = 0)
        val res = session.removeDevice()
        assertEquals(RemoveDeviceResult.ServerRevoked, res)
        assertEquals(CloudSession.DeviceState.unpaired, session.deviceState)
        // The disk is wiped, not just memory: the credential and the rider's
        // data are both gone, so the next launch is not paired again.
        assertNull(store.load())
        assertNull(cache.load(CloudRoute.Dashboard))
    }

    @Test
    fun removeDevice404ReturnsLocalFallbackAndWipesLocal() = runTest {
        makePairedSession { request ->
            when {
                request.url.contains("/revoke") ->
                    CloudResponse(404, ByteArray(0), null, nowMillis)
                else -> throw AssertionError("unexpected ${request.url}")
            }
        }
        cache.store(listOf(profileItem(3)), 3, CloudRoute.Dashboard, full = true, generation = 0)

        val res = session.removeDevice()
        assertEquals(RemoveDeviceResult.LocalFallback, res)
        assertEquals(CloudSession.DeviceState.unpaired, session.deviceState)
        assertNull(store.load())
        assertNull(cache.load(CloudRoute.Dashboard))
    }

    @Test
    fun removeDevice401WithTrustedDateReturnsLocalFallbackAndWipesLocal() = runTest {
        makePairedSession { request ->
            when {
                request.url.contains("/revoke") ->
                    CloudResponse(401, ByteArray(0), null, nowMillis)
                else -> throw AssertionError("unexpected ${request.url}")
            }
        }
        cache.store(listOf(profileItem(3)), 3, CloudRoute.Dashboard, full = true, generation = 0)

        val res = session.removeDevice()
        assertEquals(RemoveDeviceResult.LocalFallback, res)
        assertEquals(CloudSession.DeviceState.unpaired, session.deviceState)
        assertNull(store.load())
    }

    @Test
    fun removeDevice404WithSkewedDateThrowsAndKeepsLocalPairing() = runTest {
        makePairedSession { request ->
            when {
                request.url.contains("/revoke") ->
                    CloudResponse(404, ByteArray(0), null, nowMillis - 1000 * 1000L)
                else -> throw AssertionError("unexpected ${request.url}")
            }
        }
        cache.store(listOf(profileItem(3)), 3, CloudRoute.Dashboard, full = true, generation = 0)

        try {
            session.removeDevice()
            fail("Expected Failure.Server(404)")
        } catch (e: CloudSession.Failure.Server) {
            assertEquals(404, e.status)
        }

        assertEquals(CloudSession.DeviceState.paired, session.deviceState)
        assertNotNull(store.load())
    }

    @Test
    fun removeDevice404WithMissingDateHeaderThrowsAndKeepsLocalPairing() = runTest {
        makePairedSession { request ->
            when {
                request.url.contains("/revoke") ->
                    CloudResponse(404, ByteArray(0), null, null)
                else -> throw AssertionError("unexpected ${request.url}")
            }
        }
        cache.store(listOf(profileItem(3)), 3, CloudRoute.Dashboard, full = true, generation = 0)

        try {
            session.removeDevice()
            fail("Expected Failure.Server(404)")
        } catch (e: CloudSession.Failure.Server) {
            assertEquals(404, e.status)
        }

        assertEquals(CloudSession.DeviceState.paired, session.deviceState)
        assertNotNull(store.load())
    }

    @Test
    fun removeDeviceNon404ErrorThrowsAndKeepsLocalPairing() = runTest {
        makePairedSession { request ->
            when {
                request.url.contains("/revoke") ->
                    CloudResponse(500, ByteArray(0), null, nowMillis)
                else -> throw AssertionError("unexpected ${request.url}")
            }
        }
        cache.store(listOf(profileItem(3)), 3, CloudRoute.Dashboard, full = true, generation = 0)

        try {
            session.removeDevice()
            fail("Expected Failure.Server(500)")
        } catch (e: CloudSession.Failure.Server) {
            assertEquals(500, e.status)
        }

        // Credentials and cache preserved!
        assertEquals(CloudSession.DeviceState.paired, session.deviceState)
        assertNotNull(store.load())
        assertNotNull(cache.load(CloudRoute.Dashboard))
    }

    @Test
    fun removeDeviceOfflineThrowsAndKeepsLocalPairing() = runTest {
        makePairedSession { request ->
            when {
                request.url.contains("/revoke") ->
                    throw IOException("Network error")
                else -> throw AssertionError("unexpected ${request.url}")
            }
        }
        cache.store(listOf(profileItem(3)), 3, CloudRoute.Dashboard, full = true, generation = 0)

        try {
            session.removeDevice()
            fail("Expected Failure.Offline")
        } catch (_: CloudSession.Failure.Offline) {
            // expected
        }

        // Credentials and cache preserved!
        assertEquals(CloudSession.DeviceState.paired, session.deviceState)
        assertNotNull(store.load())
        assertNotNull(cache.load(CloudRoute.Dashboard))
    }

    @Test
    fun aClockSkewIsNeverBankedTowardRemoval() = runTest {
        // One session, one set of counters. The responder starts skewed and then
        // flips in-sync: if a skewed 404 were (wrongly) banked, the first
        // in-sync 404 would already be the second strike and remove the device.
        var skewed = true
        makePairedSession { request ->
            if (request.url.contains("/context/refresh")) {
                CloudResponse(404, ByteArray(0), null, nowMillis + if (skewed) 5 * 60 * 1000 else 0)
            } else {
                CloudResponse(200, ByteArray(0), null, nowMillis)
            }
        }
        // Five minutes of skew: refused as clock skew, not counted.
        expectFailure<CloudSession.Failure.ClockSkew> { session.load(CloudRoute.Dashboard) }
        assertEquals(CloudSession.DeviceState.paired, session.deviceState)

        // In sync now. The first in-sync 404 must be a *Server* strike, not
        // removal -- proof the skewed sample was not banked.
        skewed = false
        nowMillis += 120_000
        expectFailure<CloudSession.Failure.Server> { session.load(CloudRoute.Dashboard) }
        assertEquals(CloudSession.DeviceState.paired, session.deviceState)

        // Only the second in-sync 404 removes.
        nowMillis += 120_000
        expectFailure<CloudSession.Failure.DeviceRemoved> { session.load(CloudRoute.Dashboard) }
        assertEquals(CloudSession.DeviceState.removed, session.deviceState)
    }

    @Test
    fun a404WithNoDateIsNeverBankedTowardRemoval() = runTest {
        // A 404 that arrives with no readable server Date cannot rule out skew,
        // so it is thrown away rather than banked -- and takes a working
        // device through the whole test without ever removing it.
        makePairedSession { request ->
            if (request.url.contains("/context/refresh")) {
                CloudResponse(404, ByteArray(0), null, null)
            } else {
                CloudResponse(200, ByteArray(0), null, nowMillis)
            }
        }
        repeat(5) {
            // A big jump each pass: the backoff grows with every failure, so a
            // fixed small advance would start landing on the throttled side.
            nowMillis += 600_000
            expectFailure<CloudSession.Failure.Server> { session.load(CloudRoute.Dashboard) }
        }
        assertEquals(CloudSession.DeviceState.paired, session.deviceState)
        assertNotNull(store.load())
    }

    // MARK: - Throttling

    @Test
    fun aRetryAfterIsHonouredOverAComputedBackoff() = runTest {
        makePairedSession { request ->
            if (request.url.contains("/context/refresh")) {
                CloudResponse(429, ByteArray(0), retryAfterSeconds = 120.0, nowMillis)
            } else {
                CloudResponse(200, ByteArray(0), null, nowMillis)
            }
        }
        val thrown = expectFailure<CloudSession.Failure.Throttled> { session.load(CloudRoute.Dashboard) }
        assertEquals(120.0, thrown.retryAfter, 1.0)
        // Inside the window, the very next attempt is refused without a request.
        nowMillis += 30_000
        val throttled = expectFailure<CloudSession.Failure.Throttled> { session.load(CloudRoute.Dashboard) }
        assertTrue(throttled.retryAfter <= 90.0)
    }

    @Test
    fun aRetryAfterOnOneRouteGatesAnotherRoute() = runTest {
        makePairedSession { request ->
            when {
                request.url.contains("/context/refresh") ->
                    CloudResponse(200, refreshJson("ctx-1", 300.0).toByteArray(), null, nowMillis)
                // A 429 on the read plane, not the refresh: this is the 429
                // branch in page(), the one a refresh-429 never exercises.
                request.url.contains("/context/dashboard") ->
                    CloudResponse(429, ByteArray(0), retryAfterSeconds = 120.0, nowMillis)
                else -> CloudResponse(200, ByteArray(0), null, nowMillis)
            }
        }
        // The Dashboard read hits the 429 and records the device-wide backoff.
        expectFailure<CloudSession.Failure.Throttled> { session.load(CloudRoute.Dashboard) }
        // The backoff is per-device, so a different route is gated the same way
        // -- and gated *before* it sends anything.
        nowMillis += 30_000
        expectFailure<CloudSession.Failure.Throttled> { session.load(CloudRoute.Curve) }
        assertTrue(transport.requests.none { it.url.contains("/context/curve") })
        assertEquals(CloudSession.DeviceState.paired, session.deviceState)
    }

    // MARK: - Riding out the cold start

    /**
     * A sleep that records itself and charges the fake clock: the real
     * cold-start pause takes wall-clock time, and the gate arithmetic must
     * see it.
     */
    private fun chargingSleep(sleeps: MutableList<Long>) = { ms: Long ->
        sleeps += ms
        nowMillis += ms
    }

    @Test
    fun aColdStartWithNoCacheIsReportedAsWaking() = runTest {
        val sleeps = mutableListOf<Long>()
        makePairedSession(sleep = chargingSleep(sleeps)) { _ ->
            // The timeout charges the transport's whole request timeout.
            nowMillis += 60_000
            throw SocketTimeoutException("Read timed out")
        }
        expectFailure<CloudSession.Failure.Waking> { session.load(CloudRoute.Dashboard) }
        assertEquals("one try and one retry, no more", 2, transport.requests.size)
        // A read inside the gate hears the same thing, not a 429's wording --
        // and it costs no request.
        expectFailure<CloudSession.Failure.Waking> { session.load(CloudRoute.Dashboard) }
        assertEquals(2, transport.requests.size)
        // One 3s pause, and no move toward removal.
        assertEquals(listOf(3_000L), sleeps)
        assertEquals(CloudSession.DeviceState.paired, session.deviceState)
        assertNotNull(store.load())
    }

    @Test
    fun aTimeoutNeverCountsTowardRemoval() = runTest {
        val sleeps = mutableListOf<Long>()
        var idx = 0
        makePairedSession(sleep = chargingSleep(sleeps)) { _ ->
            val i = idx++
            if (i < 2) {
                nowMillis += 60_000
                throw SocketTimeoutException("Read timed out")
            }
            // Past the two timeouts the server is up, and the credential is
            // already gone: a real, in-sync 404.
            CloudResponse(404, ByteArray(0), null, nowMillis)
        }
        cache.store(listOf(profileItem(4)), 4, CloudRoute.Dashboard, full = true, generation = 0)

        // Both timeouts ride out; the cache shows.
        val first = session.load(CloudRoute.Dashboard)
        assertEquals(CloudSnapshot.Source.cache, first.source)
        assertEquals(listOf(3_000L), sleeps)

        // Past the short gate, the server's real answer is a first strike --
        // not a second, because the timeouts counted for nothing.
        nowMillis += 11_000
        val refused = session.load(CloudRoute.Dashboard)
        assertEquals(CloudSnapshot.Source.cache, refused.source)
        assertEquals(3, transport.requests.size)
        assertEquals(CloudSession.DeviceState.paired, session.deviceState)
        assertNotNull(store.load())
        assertNotNull(cache.load(CloudRoute.Dashboard))
    }

    @Test
    fun aLostConnectionIsRetriedOnTheRefreshButNotOnAPage() = runTest {
        val sleeps = mutableListOf<Long>()
        var idx = 0
        makePairedSession(sleep = chargingSleep(sleeps)) { _ ->
            val i = idx++
            if (i == 0 || i == 2) throw SocketException("Connection reset by peer")
            CloudResponse(200, refreshJson("ctx-1", 300.0).toByteArray(), null, nowMillis)
        }
        cache.store(listOf(profileItem(4)), 4, CloudRoute.Dashboard, full = true, generation = 0)

        val snapshot = session.load(CloudRoute.Dashboard)
        assertEquals("the page's lost connection is offline", CloudSnapshot.Source.cache, snapshot.source)
        assertEquals(
            "the refresh's lost connection was retried",
            2,
            transport.requests.count { it.url.contains("/context/refresh") },
        )
        assertEquals(
            "the page's was not",
            1,
            transport.requests.count { it.url.contains("/context/dashboard") },
        )
        assertEquals(listOf(3_000L), sleeps)
    }

    @Test
    fun aConcurrentColdStartTimeoutNeverShortensARetryAfter() = runTest {
        val sleeps = mutableListOf<Long>()
        val retrySent = CompletableDeferred<Unit>()
        val openGate = CompletableDeferred<Unit>()
        var idx = 0
        makePairedSession(sleep = chargingSleep(sleeps)) { request ->
            val i = idx++
            when {
                request.url.contains("/context/refresh") ->
                    CloudResponse(200, refreshJson("ctx-1", 300.0).toByteArray(), null, nowMillis)
                request.url.contains("/context/activities") -> {
                    if (i == 1) {
                        nowMillis += 60_000
                        throw SocketTimeoutException("Read timed out")
                    }
                    // The retry: held until the dashboard has met its 429,
                    // then it times out too (its minute is charged by the
                    // test).
                    retrySent.complete(Unit)
                    openGate.await()
                    throw SocketTimeoutException("Read timed out")
                }
                else ->
                    if (i == 3) {
                        CloudResponse(429, ByteArray(0), retryAfterSeconds = 120.0, nowMillis)
                    } else {
                        CloudResponse(200, collectionJson(listOf(profileItem(5)), 5, null).toByteArray(), null, null)
                    }
            }
        }
        cache.store(listOf(profileItem(4)), 4, CloudRoute.Dashboard, full = true, generation = 0)

        // A page in flight, its retry held.
        val activities = async { runCatching { session.load(CloudRoute.Activities) } }
        retrySent.await()
        // Most of the retry's minute passes while it is held.
        nowMillis += 57_000

        // Meanwhile the dashboard read meets a 429.
        val refused = session.load(CloudRoute.Dashboard)
        assertEquals("the dashboard met the 429", CloudSnapshot.Source.cache, refused.source)
        assertEquals(4, transport.requests.size)
        val dashboardReads = { transport.requests.count { it.url.contains("/context/dashboard") } }
        assertEquals(1, dashboardReads())

        // The retry times out a few seconds later, behind the 429's gate.
        nowMillis += 3_000
        openGate.complete(Unit)
        activities.await()
        assertEquals(listOf(3_000L), sleeps)

        // The rider pulls: that lifts a cold start's gate, and this is not
        // one.
        session.retryNowIfWaking()
        val pulled = session.load(CloudRoute.Dashboard)
        assertEquals(CloudSnapshot.Source.cache, pulled.source)
        assertEquals("nothing may be sent 3s into a 120s Retry-After", 4, transport.requests.size)

        nowMillis += 116_000  // 119s after the 429
        session.load(CloudRoute.Dashboard)
        assertEquals(4, transport.requests.size)

        nowMillis += 2_000
        val recovered = session.load(CloudRoute.Dashboard)
        assertEquals(CloudSnapshot.Source.network, recovered.source)
        assertEquals(2, dashboardReads())
    }

    @Test
    fun aColdStartTimeoutNeverShortensTheGapBetweenTwoRemovalStrikes() = runTest {
        val sleeps = mutableListOf<Long>()
        val retrySent = CompletableDeferred<Unit>()
        val openGate = CompletableDeferred<Unit>()
        var idx = 0
        makePairedSession(sleep = chargingSleep(sleeps)) { request ->
            val i = idx++
            when {
                request.url.contains("/context/refresh") ->
                    if (i == 0) {
                        CloudResponse(200, refreshJson("ctx-1", 300.0).toByteArray(), null, nowMillis)
                    } else {
                        // In sync: a real rejection, one strike at a time.
                        CloudResponse(404, ByteArray(0), null, nowMillis)
                    }
                else -> {  // activities
                    if (i == 1) {
                        nowMillis += 60_000
                        throw SocketTimeoutException("Read timed out")
                    }
                    retrySent.complete(Unit)
                    openGate.await()
                    throw SocketTimeoutException("Read timed out")
                }
            }
        }

        // A page in flight on a valid token, its retry held.
        val activities = async { runCatching { session.load(CloudRoute.Activities) } }
        retrySent.await()
        // With most of the token's remaining life gone, the refresh is
        // refused: the first strike.
        nowMillis += 180_000
        val firstStrikeAt = nowMillis
        expectFailure<CloudSession.Failure.Server> { session.load(CloudRoute.Activities) }
        val refreshCount = { transport.requests.count { it.url.contains("/context/refresh") } }
        assertEquals(2, refreshCount())

        // The page's retry times out a few seconds later, and the rider
        // pulls.
        nowMillis += 3_000
        openGate.complete(Unit)
        activities.await()
        session.retryNowIfWaking()

        // The first strike's gap is still in force: throttling, not a second
        // strike, and no refresh goes out inside it.
        expectFailure<CloudSession.Failure.Throttled> { session.load(CloudRoute.Activities) }
        assertEquals("no second signed refresh inside the strike gap", 2, refreshCount())
        assertEquals(CloudSession.DeviceState.paired, session.deviceState)
        assertNotNull(store.load())

        // Past the gap the second strike is taken, at least baseBackoff/2
        // after the first.
        nowMillis += (CloudSession.baseBackoff * 1000).toLong()
        expectFailure<CloudSession.Failure.DeviceRemoved> { session.load(CloudRoute.Activities) }
        assertTrue(
            "the strike gap must outlast a deployment restart",
            (nowMillis - firstStrikeAt) / 1000.0 >= CloudSession.baseBackoff / 2,
        )
        assertEquals(CloudSession.DeviceState.removed, session.deviceState)
        assertNull(store.load())
    }

    @Test
    fun aRefusalDuringAColdStartGateNeitherShortensItNorLeavesItLiftable() = runTest {
        val sleeps = mutableListOf<Long>()
        val dashboardSent = CompletableDeferred<Unit>()
        val openGate = CompletableDeferred<Unit>()
        var idx = 0
        makePairedSession(sleep = chargingSleep(sleeps)) { request ->
            val i = idx++
            when {
                request.url.contains("/context/refresh") ->
                    CloudResponse(200, refreshJson("ctx-1", 300.0).toByteArray(), null, nowMillis)
                request.url.contains("/context/activities") -> {
                    nowMillis += 60_000
                    throw SocketTimeoutException("Read timed out")
                }
                else -> {  // dashboard
                    if (i == 1) {
                        dashboardSent.complete(Unit)
                        openGate.await()
                        CloudResponse(429, ByteArray(0), retryAfterSeconds = 2.0, nowMillis)
                    } else {
                        CloudResponse(200, collectionJson(listOf(profileItem(5)), 5, null).toByteArray(), null, null)
                    }
                }
            }
        }
        cache.store(listOf(profileItem(4)), 4, CloudRoute.Dashboard, full = true, generation = 0)

        // A dashboard read in flight while the activities page times out
        // twice.
        val dashboard = async { runCatching { session.load(CloudRoute.Dashboard) } }
        dashboardSent.await()
        expectFailure<CloudSession.Failure.Waking> { session.load(CloudRoute.Activities) }
        assertEquals(4, transport.requests.size)

        // Then the dashboard read comes back with a short Retry-After: it
        // takes the gate, and the pull may not lift it.
        openGate.complete(Unit)
        dashboard.await()
        session.retryNowIfWaking()
        session.load(CloudRoute.Dashboard)
        assertEquals("the pull may not lift the server's gate", 4, transport.requests.size)

        nowMillis += ((CloudSession.coldStartBackoff - 1) * 1000).toLong()
        session.load(CloudRoute.Dashboard)
        assertEquals(
            "a 2s Retry-After must not cut the 10s gate already in force",
            4,
            transport.requests.size,
        )

        nowMillis += 2_000
        val recovered = session.load(CloudRoute.Dashboard)
        assertEquals(CloudSnapshot.Source.network, recovered.source)
        assertEquals(5, transport.requests.size)
    }

    @Test
    fun aColdStartGateIsLiftableByTheRidersPull() = runTest {
        // The lift a rider asks for must actually work: it clears a cold start's
        // gate, so the next read goes out immediately instead of waiting for the
        // gate to expire. Removing the lift leaves this red.
        val sleeps = mutableListOf<Long>()
        makePairedSession(sleep = chargingSleep(sleeps)) { request ->
            if (request.url.contains("/context/refresh")) {
                CloudResponse(200, refreshJson("ctx-1", 300.0).toByteArray(), null, nowMillis)
            } else {
                nowMillis += 60_000
                throw SocketTimeoutException("Read timed out")
            }
        }
        expectFailure<CloudSession.Failure.Waking> { session.load(CloudRoute.Dashboard) }
        // Inside the gate, a read costs no request and no new pause.
        val inGate = transport.requests.size
        expectFailure<CloudSession.Failure.Waking> { session.load(CloudRoute.Dashboard) }
        assertEquals(inGate, transport.requests.size)
        // The pull lifts the gate: the next read goes out now, not later.
        session.retryNowIfWaking()
        runCatching { session.load(CloudRoute.Dashboard) }
        assertTrue("the pull lifted the gate, so a request went out", transport.requests.size > inGate)
    }

    @Test
    fun aResetAsASslExceptionIsAWakeOnTheRefresh() = runTest {
        // Over HTTPS a dropped connection surfaces as an SSLException, not a
        // bare SocketException: the wake's first request still rides it out.
        val sleeps = mutableListOf<Long>()
        makePairedSession(sleep = chargingSleep(sleeps)) { request ->
            if (request.url.contains("/context/refresh")) {
                throw SSLException("Connection reset by peer")
            }
            CloudResponse(200, refreshJson("ctx-1", 300.0).toByteArray(), null, nowMillis)
        }
        cache.store(listOf(profileItem(4)), 4, CloudRoute.Dashboard, full = true, generation = 0)
        val snapshot = session.load(CloudRoute.Dashboard)
        assertEquals(CloudSnapshot.Source.cache, snapshot.source)
        assertEquals(
            "the reset was retried on the refresh",
            2,
            transport.requests.count { it.url.contains("/context/refresh") },
        )
        assertEquals(listOf(3_000L), sleeps)
    }

    @Test
    fun aResetBuriedInTheCauseChainIsAWakeOnTheRefresh() = runTest {
        // ... or the thrown IOException carries the reset as its cause; either
        // way the refresh rides it out rather than reading it as the network.
        val sleeps = mutableListOf<Long>()
        makePairedSession(sleep = chargingSleep(sleeps)) { request ->
            if (request.url.contains("/context/refresh")) {
                throw IOException("SSL handshake", EOFException("Connection reset"))
            }
            CloudResponse(200, refreshJson("ctx-1", 300.0).toByteArray(), null, nowMillis)
        }
        cache.store(listOf(profileItem(4)), 4, CloudRoute.Dashboard, full = true, generation = 0)
        val snapshot = session.load(CloudRoute.Dashboard)
        assertEquals(CloudSnapshot.Source.cache, snapshot.source)
        assertEquals(
            "the wrapped reset was retried on the refresh",
            2,
            transport.requests.count { it.url.contains("/context/refresh") },
        )
        assertEquals(listOf(3_000L), sleeps)
    }

    @Test
    fun aRefusedConnectionIsNotAWake() = runTest {
        // A refused connection is the network, not a scaled-to-zero server: it
        // is not retried as a wake and leaves no cold-start pause behind.
        val sleeps = mutableListOf<Long>()
        makePairedSession(sleep = chargingSleep(sleeps)) { request ->
            if (request.url.contains("/context/refresh")) {
                throw ConnectException("Connection refused")
            }
            CloudResponse(200, refreshJson("ctx-1", 300.0).toByteArray(), null, nowMillis)
        }
        cache.store(listOf(profileItem(4)), 4, CloudRoute.Dashboard, full = true, generation = 0)
        val snapshot = session.load(CloudRoute.Dashboard)
        assertEquals(CloudSnapshot.Source.cache, snapshot.source)
        assertEquals(
            "a refused connection is not retried as a wake",
            1,
            transport.requests.count { it.url.contains("/context/refresh") },
        )
        assertTrue("a refused connection leaves no cold-start pause", sleeps.isEmpty())
    }

    @Test
    fun aColdStartRetryDoesNotGoOutForADepartedIdentity() = runTest {
        // The rider signs out during the wake's 3s pause. The retry must not go
        // out for the device that has already left.
        var attempt = 0
        makePairedSession(sleep = { ms ->
            session.signOut()
            nowMillis += ms
        }) { _ ->
            attempt += 1
            if (attempt == 1) {
                throw SocketException("Connection reset by peer")
            }
            throw AssertionError("the retry went out for a signed-out device")
        }
        expectFailure<CloudSession.Failure.NotPaired> { session.load(CloudRoute.Dashboard) }
        assertEquals(1, attempt)
    }

    @Test
    fun aColdStartGateIsNotBankedAgainstADepartedIdentity() = runTest {
        // The rider signs out as the wake's retry lands: the timeout must not
        // bank a gate against the identity that will pair next.
        var attempt = 0
        makePairedSession(sleep = { ms -> nowMillis += ms }) { _ ->
            attempt += 1
            if (attempt == 2) session.signOut()
            throw SocketTimeoutException("Read timed out")
        }
        expectFailure<CloudSession.Failure.NotPaired> { session.load(CloudRoute.Dashboard) }
        assertEquals(2, attempt)
    }

    @Test
    fun cachedServesLastKnownDataOnlyForTheCurrentIdentity() = runTest {
        // A sign-out's disk wipe can lag the in-memory state; until it lands,
        // the rows on disk are the previous device's. Last-known data is only
        // the current identity's, so the read refuses rather than serves them.
        makePairedSession { request ->
            if (request.url.contains("/context/refresh")) {
                CloudResponse(200, refreshJson("ctx-1", 300.0).toByteArray(), null, nowMillis)
            } else {
                throw AssertionError("no network expected: ${request.url}")
            }
        }
        cache.store(listOf(profileItem(4)), 4, CloudRoute.Dashboard, full = true, generation = 0)
        assertNotNull(session.cached(CloudRoute.Dashboard))
        session.signOut()
        assertNull(session.cached(CloudRoute.Dashboard))
    }

    @Test
    fun cachedServesNothingWhenNotPaired() = runTest {
        // A process that started unpaired must not hand out leftover rows a
        // prior identity left on disk before its wipe ran.
        makeSession { request ->
            throw AssertionError("no network expected: ${request.url}")
        }
        cache.store(listOf(profileItem(4)), 4, CloudRoute.Dashboard, full = true, generation = 0)
        assertNull(session.cached(CloudRoute.Dashboard))
    }

    // MARK: - Multi-page walk

    @Test
    fun aPageWalkStopsAtTheEndAndStoresTheCheckpoint() = runTest {
        makePairedSession { request ->
            when {
                request.url.contains("/context/refresh") ->
                    CloudResponse(200, refreshJson("ctx-1", 300.0).toByteArray(), null, nowMillis)
                request.url.contains("cursor=c1") ->
                    CloudResponse(200, collectionJson(listOf(objectItem("a-2", 2)), 2, null).toByteArray(), null, null)
                request.url.contains("/context/activities") ->
                    CloudResponse(200, collectionJson(listOf(objectItem("a-1", 1)), 1, "c1").toByteArray(), null, null)
                else -> throw AssertionError("unexpected ${request.url}")
            }
        }
        val snapshot = session.load(CloudRoute.Activities)
        assertEquals(CloudSnapshot.Source.network, snapshot.source)
        assertEquals(2, snapshot.revision)
        assertEquals(2, snapshot.items.size)
        assertEquals(2, cache.load(CloudRoute.Activities)?.revision)
    }

    @Test
    fun a413CollectionResponseRetainsExistingCache() = runTest {
        makePairedSession { request ->
            when {
                request.url.contains("/context/refresh") ->
                    CloudResponse(200, refreshJson("ctx-1", 300.0).toByteArray(), null, nowMillis)
                else ->
                    CloudResponse(413, """{"code":"collection_too_large"}""".toByteArray(), null, null)
            }
        }
        // Pre-seed cache with existing item
        cache.store(listOf(profileItem(1)), 1, CloudRoute.Profile, full = true, generation = 0)

        val snapshot = session.load(CloudRoute.Profile)
        assertEquals(CloudSnapshot.Source.cache, snapshot.source)
        assertEquals(1, snapshot.items.size)
    }

    @Test
    fun aWalkCutOffAtThePageLimitDoesNotAdvanceTheCheckpoint() = runTest {
        // Every page carries a next cursor: the walk hits the page limit.
        makePairedSession { request ->
            when {
                request.url.contains("/context/refresh") ->
                    CloudResponse(200, refreshJson("ctx-1", 300.0).toByteArray(), null, nowMillis)
                else ->
                    CloudResponse(200, collectionJson(listOf(objectItem("x", 1)), 1, "next").toByteArray(), null, null)
            }
        }
        val snapshot = session.load(CloudRoute.Activities)
        assertEquals(CloudSnapshot.Source.network, snapshot.source)
        // A truncated walk must not write a checkpoint it did not earn.
        assertNull(cache.load(CloudRoute.Activities))
    }

    @Test
    fun aCollectionReadSendsTheBoundedPageLimit() = runTest {
        // The server's default page (100 objects at up to 512 KiB each)
        // can out-run the transport cap, and a truncated page fails on
        // every read, not just the first; the client bounds the page
        // itself.
        makePairedSession { request ->
            when {
                request.url.contains("/context/refresh") ->
                    CloudResponse(200, refreshJson("ctx-1", 300.0).toByteArray(), null, nowMillis)
                else ->
                    CloudResponse(200, collectionJson(listOf(profileItem(1)), 1, null).toByteArray(), null, null)
            }
        }
        session.load(CloudRoute.Dashboard)
        val request = transport.requests.first { it.url.contains("/context/dashboard") }
        assertTrue(
            "the page limit keeps a worst-case page under the transport cap",
            request.url.contains("limit=${CloudClient.COLLECTION_PAGE_LIMIT}"),
        )
    }

    @Test
    fun anUnpaginatedCollectionReadDoesNotSendALimit() = runTest {
        makePairedSession { request ->
            when {
                request.url.contains("/context/refresh") ->
                    CloudResponse(200, refreshJson("ctx-1", 300.0).toByteArray(), null, nowMillis)
                else ->
                    CloudResponse(200, collectionJson(listOf(profileItem(1)), 1, null).toByteArray(), null, null)
            }
        }
        session.load(CloudRoute.Profile)
        val request = transport.requests.first { it.url.contains("/context/profile") }
        assertFalse(
            "unpaginated routes must not send limit query parameter",
            request.url.contains("limit="),
        )
    }

    // MARK: - Restart: the cache must not out-veto a new process

    @Test
    fun aRestartedSessionWritesToThePersistentCache() = runTest {
        // The "database": rows that survive a process restart, shared by the
        // two cache instances. Each cache keeps its own in-memory identity
        // gate -- the shape of the Room cache, whose gate is process-local
        // while the rows are durable. This pins the contract a restarted
        // session must meet against that shape: the write lands, the
        // checkpoint advances, and the read asks a delta from the old
        // checkpoint. It does not run RoomSnapshotCache itself -- a JVM test
        // has no Context to open a file-backed Room database, and the
        // dependency rule bars Robolectric -- so it is the contract half of
        // the restart fix; the gate half is GenerationGateTest, and the
        // Room class is verified on device.
        val disk = HashMap<CloudRoute, CachedCollection>()
        val sinceSeen = mutableListOf<Int?>()
        val client = CloudClient(
            "http",
            "host",
            signer,
            transport = FakeTransport { request ->
                when {
                    request.url.contains("/devices/pair") ->
                        CloudResponse(200, pairingJson().toByteArray(), null, nowMillis)
                    request.url.contains("/context/refresh") ->
                        CloudResponse(200, refreshJson("ctx", 300.0).toByteArray(), null, nowMillis)
                    request.url.contains("/context/dashboard") -> {
                        // One query parameter at a time: the read also
                        // carries the bounded page limit.
                        val since = request.url.substringAfter("since=", missingDelimiterValue = "")
                            .substringBefore("&")
                            .takeIf { it.isNotEmpty() }?.toIntOrNull()
                        sinceSeen += since
                        if (since == null) {
                            // The first launch's full read.
                            CloudResponse(200, collectionJson(listOf(profileItem(5)), 5, null).toByteArray(), null, null)
                        } else {
                            // The restarted launch's delta from the stored checkpoint.
                            CloudResponse(200, collectionJson(listOf(profileItem(8)), 8, null).toByteArray(), null, null)
                        }
                    }
                    else -> throw AssertionError("unexpected ${request.url}")
                }
            },
            clock = { nowMillis / 1000 },
        )

        // First launch: pair, read, store.
        val firstStore = InMemoryDeviceCredentialStore()
        val first = CloudSession(
            client = client,
            credentials = firstStore,
            cache = InMemorySnapshotCache({ nowMillis }, disk),
            clock = { nowMillis },
            random = { 0.5 },
        )
        first.pair("THE-CODE", "bike phone")
        val firstRead = first.load(CloudRoute.Dashboard)
        assertEquals(CloudSnapshot.Source.network, firstRead.source)
        assertEquals(5, disk[CloudRoute.Dashboard]?.revision)

        // Restart: the credential and the rows are durable; the identity is
        // not. A fresh session starts a fresh generation against the same
        // rows -- and it must be able to write to them.
        val secondStore = InMemoryDeviceCredentialStore().apply { save(firstStore.load()!!) }
        val second = CloudSession(
            client = client,
            credentials = secondStore,
            cache = InMemorySnapshotCache({ nowMillis }, disk),
            clock = { nowMillis },
            random = { 0.5 },
        )
        val secondRead = second.load(CloudRoute.Dashboard)
        assertEquals(CloudSnapshot.Source.network, secondRead.source)
        // The write landed and the checkpoint advanced past the first launch's.
        assertEquals(8, secondRead.revision)
        assertEquals(8, disk[CloudRoute.Dashboard]?.revision)
        // And the second read asked for a delta from the first launch's
        // checkpoint, not a full refetch.
        assertEquals(listOf<Int?>(null, 5), sinceSeen)
    }

    // MARK: - The removal gate

    @Test
    fun anUnfinishedRemovalIsCompletedOnTheNextStart() {
        // A prior launch's removal wiped the cache, then the credential wipe
        // failed and left the gate pending with the credential still on disk.
        val gate = InMemoryRemovalGate()
        gate.markPending()
        val credentialStore = InMemoryDeviceCredentialStore().apply { save(paired) }
        val disk = HashMap<CloudRoute, CachedCollection>()
        val cache = InMemorySnapshotCache({ nowMillis }, disk)
        cache.store(listOf(profileItem(4)), 4, CloudRoute.Dashboard, full = true, generation = 0)

        // Constructing the session completes the removal and clears the flag.
        val client = noNetworkClient()
        val session = CloudSession(
            client = client,
            credentials = credentialStore,
            cache = cache,
            removalGate = gate,
            clock = { nowMillis },
            random = { 0.5 },
        )
        assertEquals(CloudSession.DeviceState.unpaired, session.deviceState)
        assertFalse(gate.isPending())
        assertNull(credentialStore.load())
        assertNull(cache.load(CloudRoute.Dashboard))
    }

    @Test
    fun aFailedRemovalRetryKeepsTheGatePending() {
        // The wipe fails again: the cache is still wiped first, the flag stays
        // set, credentials are not loaded, and the session starts removed (#588 H7).
        val gate = InMemoryRemovalGate()
        gate.markPending()
        val events = mutableListOf<String>()
        var loadCalled = false
        val innerCache = InMemorySnapshotCache({ nowMillis })
        innerCache.store(listOf(profileItem(4)), 4, CloudRoute.Dashboard, full = true, generation = 0)
        val cache = object : SnapshotCache by innerCache {
            override fun removeAll(generation: Long) {
                events.add("cache.removeAll")
                innerCache.removeAll(generation)
            }
        }
        val credentialStore = object : DeviceCredentialStore {
            override fun load(): PairedDevice? {
                loadCalled = true
                return paired
            }
            override fun save(device: PairedDevice) {}
            override fun clear() {
                events.add("credentials.clear")
                throw IOException("disk full")
            }
            override fun loadLocal(): LocalCredentials? = null
            override fun saveLocal(credentials: LocalCredentials) {}
            override fun clearLocal() {}
        }
        val session = CloudSession(
            client = noNetworkClient(),
            credentials = credentialStore,
            cache = cache,
            removalGate = gate,
            clock = { nowMillis },
            random = { 0.5 },
        )
        assertTrue(gate.isPending())
        assertFalse(session.isPaired)
        assertEquals(CloudSession.DeviceState.removed, session.deviceState)
        assertFalse(loadCalled)
        assertNull(innerCache.load(CloudRoute.Dashboard))
        assertEquals(listOf("cache.removeAll", "credentials.clear"), events)
    }

    @Test
    fun removeDeviceCompletesDiskWipeWhenCallerCancelledAtEachSuspensionPoint() = runTest {
        val points = listOf("markPending", "cache.removeAll", "credentials.clear", "clearPending")
        for (cancelAt in points) {
            val innerStore = InMemoryDeviceCredentialStore().apply { save(paired) }
            val innerCache = InMemorySnapshotCache({ nowMillis })
            innerCache.store(listOf(profileItem(3)), 3, CloudRoute.Dashboard, full = true, generation = 0)
            val innerGate = InMemoryRemovalGate()
            var callerJob: Job? = null

            val gate = object : RemovalGate {
                override fun isPending(): Boolean = innerGate.isPending()
                override fun markPending() {
                    innerGate.markPending()
                    if (cancelAt == "markPending") callerJob?.cancel()
                }
                override fun clearPending() {
                    if (cancelAt == "clearPending") callerJob?.cancel()
                    innerGate.clearPending()
                }
            }
            val cache = object : SnapshotCache by innerCache {
                override fun removeAll(generation: Long) {
                    if (cancelAt == "cache.removeAll") callerJob?.cancel()
                    innerCache.removeAll(generation)
                }
            }
            val credStore = object : DeviceCredentialStore by innerStore {
                override fun clear() {
                    if (cancelAt == "credentials.clear") callerJob?.cancel()
                    innerStore.clear()
                }
            }
            val client = CloudClient(
                "http",
                "host",
                signer,
                FakeTransport { CloudResponse(200, """{"revoked":true}""".toByteArray(), null, nowMillis) },
            ) { nowMillis / 1000 }
            val currentSession = CloudSession(
                client = client,
                credentials = credStore,
                cache = cache,
                removalGate = gate,
                clock = { nowMillis },
                random = { 0.5 },
            )

            callerJob = launch { currentSession.removeDevice() }
            callerJob.join()

            // NonCancellable finished the disk wipe immediately, before any restart.
            assertNull("cancelAt=$cancelAt before rebuild store", innerStore.load())
            assertNull("cancelAt=$cancelAt before rebuild cache", innerCache.load(CloudRoute.Dashboard))
            assertFalse("cancelAt=$cancelAt before rebuild gate", innerGate.isPending())

            val rebuilt = CloudSession(
                client = noNetworkClient(),
                credentials = innerStore,
                cache = innerCache,
                removalGate = innerGate,
                clock = { nowMillis },
                random = { 0.5 },
            )
            assertFalse("cancelAt=$cancelAt left session paired", rebuilt.isPaired)
            assertEquals("cancelAt=$cancelAt", CloudSession.DeviceState.unpaired, rebuilt.deviceState)
        }
    }

    @Test
    fun removeDiskCacheThrowMarksPendingAndClearsCredentials() = runTest {
        val innerStore = InMemoryDeviceCredentialStore().apply { save(paired) }
        val innerCache = InMemorySnapshotCache({ nowMillis })
        innerCache.store(listOf(profileItem(3)), 3, CloudRoute.Dashboard, full = true, generation = 0)
        val innerGate = InMemoryRemovalGate()
        val failingCache = object : SnapshotCache by innerCache {
            override fun removeAll(generation: Long) {
                throw IOException("cache locked")
            }
        }
        val currentSession = CloudSession(
            client = noNetworkClient(),
            credentials = innerStore,
            cache = failingCache,
            removalGate = innerGate,
            clock = { nowMillis },
            random = { 0.5 },
        )

        try {
            currentSession.signOut()
            fail("Expected IOException")
        } catch (_: IOException) {
            // expected
        }

        assertTrue(innerGate.isPending())
        assertNull(innerStore.load())

        val rebuilt = CloudSession(
            client = noNetworkClient(),
            credentials = innerStore,
            cache = innerCache,
            removalGate = innerGate,
            clock = { nowMillis },
            random = { 0.5 },
        )
        assertFalse(rebuilt.isPaired)
        assertEquals(CloudSession.DeviceState.unpaired, rebuilt.deviceState)
        assertNull(innerCache.load(CloudRoute.Dashboard))
        assertFalse(innerGate.isPending())
    }

    @Test
    fun pairCompletesCommitWhenCallerCancelledAtEachSuspensionPoint() = runTest {
        val points = listOf("cache.removeAll", "credentials.save", "clearPending")
        for (cancelAt in points) {
            val innerStore = InMemoryDeviceCredentialStore()
            val innerCache = InMemorySnapshotCache({ nowMillis })
            innerCache.store(listOf(profileItem(9)), 9, CloudRoute.Dashboard, full = true, generation = 0)
            val innerGate = InMemoryRemovalGate()
            var callerJob: Job? = null

            val gate = object : RemovalGate {
                override fun isPending(): Boolean = innerGate.isPending()
                override fun markPending() = innerGate.markPending()
                override fun clearPending() {
                    if (cancelAt == "clearPending") callerJob?.cancel()
                    innerGate.clearPending()
                }
            }
            val cache = object : SnapshotCache by innerCache {
                override fun removeAll(generation: Long) {
                    if (cancelAt == "cache.removeAll") callerJob?.cancel()
                    innerCache.removeAll(generation)
                }
            }
            val credStore = object : DeviceCredentialStore by innerStore {
                override fun save(device: PairedDevice) {
                    if (cancelAt == "credentials.save") callerJob?.cancel()
                    innerStore.save(device)
                }
            }
            val client = CloudClient(
                "http",
                "host",
                signer,
                FakeTransport { CloudResponse(200, pairingJson().toByteArray(), null, nowMillis) },
            ) { nowMillis / 1000 }
            val currentSession = CloudSession(
                client = client,
                credentials = credStore,
                cache = cache,
                removalGate = gate,
                clock = { nowMillis },
                random = { 0.5 },
            )
            innerGate.markPending()

            callerJob = launch { currentSession.pair("THE-CODE", "bike phone") }
            callerJob.join()

            assertTrue("cancelAt=$cancelAt", currentSession.isPaired)
            assertEquals("cancelAt=$cancelAt", CloudSession.DeviceState.paired, currentSession.deviceState)
            assertNotNull("cancelAt=$cancelAt", innerStore.load())
            assertNull("cancelAt=$cancelAt", innerCache.load(CloudRoute.Dashboard))
            assertFalse("cancelAt=$cancelAt", innerGate.isPending())
        }
    }

    /** A client that must never touch the network; these tests run init only. */
    private fun noNetworkClient(): CloudClient = CloudClient(
        "http",
        "host",
        signer,
        transport = FakeTransport { throw AssertionError("no network expected") },
        clock = { nowMillis / 1000 },
    )

    // MARK: - Secret hygiene

    @Test
    fun bearerSecretsDoNotAppearInToString() {
        val device = PairedDevice("cred-1", signingNamespace, "SECRET-SUB", listOf("read"), "bike")
        assertFalse(device.toString().contains("SECRET-SUB"))
        val local = LocalCredential("https://host", "SECRET-TOKEN")
        assertFalse(local.toString().contains("SECRET-TOKEN"))
        val localCreds = LocalCredentials("https://host", "SECRET-TOKEN")
        assertFalse(localCreds.toString().contains("SECRET-TOKEN"))
        val localReq = LocalRequest("POST", "https://host", mapOf("Authorization" to "Bearer SECRET-TOKEN", "Cookie" to "session=SECRET-COOKIE"))
        assertFalse(localReq.toString().contains("SECRET-TOKEN"))
        assertFalse(localReq.toString().contains("SECRET-COOKIE"))
        val localResp = LocalResponse(200, ByteArray(0), "https://host", mapOf("Set-Cookie" to listOf("session=SECRET-COOKIE"), "Authorization" to listOf("Bearer SECRET-TOKEN")))
        assertFalse(localResp.toString().contains("SECRET-TOKEN"))
        assertFalse(localResp.toString().contains("SECRET-COOKIE"))
        val pairing = PairingResult(device, "SECRET-CTX", 300.0)
        assertFalse(pairing.toString().contains("SECRET-CTX"))
        val refresh = RefreshOutcome("SECRET-CTX", 300.0, nowMillis)
        assertFalse(refresh.toString().contains("SECRET-CTX"))
    }

    // MARK: - The bounded activity-object cache (iOS #351, #358)

    @Test
    fun anActivityDetailIsCachedForTheSession() = runTest {
        makePairedSession { request ->
            when {
                request.url.contains("/context/refresh") ->
                    CloudResponse(200, refreshJson("ctx-1", 300.0).toByteArray(), null, nowMillis)
                request.url.contains("/activities/activity-detail-17") ->
                    CloudResponse(200, activityDetailItemJson(17, 1).toByteArray(), null, null)
                else -> throw AssertionError("unexpected ${request.url}")
            }
        }
        session.activityDetail(17)
        session.activityDetail(17)
        assertEquals(
            "the second open reads the in-memory copy, not the network",
            1,
            transport.requests.count { it.url.contains("/activities/activity-detail-17") },
        )
    }

    @Test
    fun anExpiredActivityObjectIsRefetched() = runTest {
        makePairedSession { request ->
            when {
                request.url.contains("/context/refresh") ->
                    CloudResponse(200, refreshJson("ctx-1", 300.0).toByteArray(), null, nowMillis)
                request.url.contains("/activities/activity-detail-17") ->
                    CloudResponse(200, activityDetailItemJson(17, 1).toByteArray(), null, null)
                else -> throw AssertionError("unexpected ${request.url}")
            }
        }
        session.activityDetail(17)
        // Exactly at the bound the entry is still fresh (<=), one millisecond
        // past it is not: the refresh protocol carries no detail revision, so
        // the age bound is what makes an in-place edit eventually visible.
        nowMillis += CloudSession.activityObjectCacheLifetimeMs
        session.activityDetail(17)
        assertEquals(
            "at the bound the copy is still served",
            1,
            transport.requests.count { it.url.contains("/activities/activity-detail-17") },
        )
        nowMillis += 1
        session.activityDetail(17)
        assertEquals(
            "past the bound the copy is refetched",
            2,
            transport.requests.count { it.url.contains("/activities/activity-detail-17") },
        )
    }

    @Test
    fun theActivityObjectCacheIsBoundedAndPrefersStreamsForEviction() = runTest {
        makePairedSession { request ->
            when {
                request.url.contains("/context/refresh") ->
                    CloudResponse(200, refreshJson("ctx-1", 300.0).toByteArray(), null, nowMillis)
                request.url.contains("/activities/activity-detail-") -> {
                    val id = request.url.substringAfter("/activities/activity-detail-").toInt()
                    CloudResponse(200, activityDetailItemJson(id, 1).toByteArray(), null, null)
                }
                request.url.contains("/activities/stream-") -> {
                    val id = request.url.substringAfter("/activities/stream-").toInt()
                    CloudResponse(200, activityStreamItemJson(id).toByteArray(), null, null)
                }
                else -> throw AssertionError("unexpected ${request.url}")
            }
        }
        // Eight details fill the cap exactly.
        (1..8).forEach { session.activityDetail(it) }
        // A stream for ride 8 overflows: no other stream exists, so the
        // least-recently-used detail (ride 1) goes.
        session.activityStreams(8)
        // Another stream overflows: now a stream (ride 8's) is evictable and
        // goes before any detail.
        session.activityStreams(7)
        assertEquals(
            "ride 1's detail was evicted by the first stream",
            1,
            transport.requests.count { it.url.contains("/activities/activity-detail-1") },
        )
        // It was evicted, so the next open costs a request. Re-inserting it
        // evicts the only other stream (ride 7's).
        session.activityDetail(1)
        assertEquals(
            "the evicted detail is fetched again",
            2,
            transport.requests.count { it.url.contains("/activities/activity-detail-1") },
        )
        // Ride 8's stream was evicted by ride 7's, and ride 7's was evicted
        // by ride 1's re-insert: both cost requests, everything else served
        // from memory.
        session.activityStreams(8)
        session.activityStreams(7)
        session.activityDetail(3)
        assertEquals(
            "ride 8's stream was evicted and is fetched again",
            2,
            transport.requests.count { it.url.contains("/activities/stream-8") },
        )
        assertEquals(
            "ride 7's stream was evicted and is fetched again",
            2,
            transport.requests.count { it.url.contains("/activities/stream-7") },
        )
        assertEquals(
            "a ride that was never evicted is served from memory",
            1,
            transport.requests.count { it.url.contains("/activities/activity-detail-3") },
        )
    }

    @Test
    fun anUnchangedRevisionKeepsTheCachedDetail() = runTest {
        makePairedSession { request ->
            when {
                request.url.contains("/context/refresh") ->
                    CloudResponse(200, refreshJson("ctx-1", 300.0).toByteArray(), null, nowMillis)
                request.url.contains("/activities/activity-detail-17") ->
                    CloudResponse(200, activityDetailItemJson(17, 1).toByteArray(), null, null)
                request.url.contains("/context/activities") ->
                    CloudResponse(
                        200,
                        collectionJson(listOf(activityItem(1)), 1, null).toByteArray(),
                        null,
                        null,
                    )
                else -> throw AssertionError("unexpected ${request.url}")
            }
        }
        session.load(CloudRoute.Activities)
        session.activityDetail(17)
        session.load(CloudRoute.Activities)
        session.activityDetail(17)
        assertEquals(
            "unchanged revision hits the cache",
            1,
            transport.requests.count { it.url.contains("/activities/activity-detail-17") },
        )
    }

    @Test
    fun aNewerRevisionInvalidatesTheCachedDetail() = runTest {
        makePairedSession { request ->
            when {
                request.url.contains("/context/refresh") ->
                    CloudResponse(200, refreshJson("ctx-1", 300.0).toByteArray(), null, nowMillis)
                request.url.contains("/activities/activity-detail-17") ->
                    CloudResponse(200, activityDetailItemJson(17, 2).toByteArray(), null, null)
                request.url.contains("/context/activities") ->
                    CloudResponse(
                        200,
                        collectionJson(listOf(activityItem(2)), 2, null).toByteArray(),
                        null,
                        null,
                    )
                else -> throw AssertionError("unexpected ${request.url}")
            }
        }
        session.activityDetail(17)
        // The ride's revision advanced in the collection: the cached detail is
        // the old one and must go.
        val snapshot = session.load(CloudRoute.Activities)
        assertEquals(2, snapshot.revision)
        session.activityDetail(17)
        assertEquals(
            "the invalidated detail is refetched",
            2,
            transport.requests.count { it.url.contains("/activities/activity-detail-17") },
        )
    }

    @Test
    fun aTombstonedActivityInvalidatesTheCachedObjects() = runTest {
        makePairedSession { request ->
            when {
                request.url.contains("/context/refresh") ->
                    CloudResponse(200, refreshJson("ctx-1", 300.0).toByteArray(), null, nowMillis)
                request.url.contains("/activities/activity-detail-17") ->
                    CloudResponse(200, activityDetailItemJson(17, 1).toByteArray(), null, null)
                request.url.contains("/activities/stream-17") ->
                    CloudResponse(200, activityStreamItemJson(17).toByteArray(), null, null)
                request.url.contains("/context/activities") ->
                    CloudResponse(
                        200,
                        collectionJson(listOf(activityTombstone(3)), 3, null).toByteArray(),
                        null,
                        null,
                    )
                else -> throw AssertionError("unexpected ${request.url}")
            }
        }
        session.activityDetail(17)
        session.activityStreams(17)
        session.load(CloudRoute.Activities)
        session.activityDetail(17)
        session.activityStreams(17)
        assertEquals(
            "the tombstone dropped the cached detail",
            2,
            transport.requests.count { it.url.contains("/activities/activity-detail-17") },
        )
        assertEquals(
            "and the cached stream",
            2,
            transport.requests.count { it.url.contains("/activities/stream-17") },
        )
    }

    @Test
    fun aRePairClearsTheActivityObjectCache() = runTest {
        makePairedSession { request ->
            when {
                request.url.contains("/devices/pair") ->
                    CloudResponse(200, pairingJson().toByteArray(), null, nowMillis)
                request.url.contains("/context/refresh") ->
                    CloudResponse(200, refreshJson("ctx-1", 300.0).toByteArray(), null, nowMillis)
                request.url.contains("/activities/activity-detail-17") ->
                    CloudResponse(200, activityDetailItemJson(17, 1).toByteArray(), null, null)
                else -> throw AssertionError("unexpected ${request.url}")
            }
        }
        session.activityDetail(17)
        // A new identity starts from nothing: the previous device's ride
        // detail is not this one's to serve.
        session.pair("THE-CODE", "bike phone")
        session.activityDetail(17)
        assertEquals(
            "the re-pair forced a fresh fetch",
            2,
            transport.requests.count { it.url.contains("/activities/activity-detail-17") },
        )
    }

    // MARK: - A detail/stream read meets a waking read app

    @Test
    fun anActivityReadRidesOutAColdStartAndHearsWaking() = runTest {
        // The read app scales to zero, so opening a ride can be the request
        // that meets a sleeping replica. A detail read is treated exactly as
        // a collection page's is: one retry, then the short waking gate.
        val sleeps = mutableListOf<Long>()
        var detailReads = 0
        makePairedSession(sleep = chargingSleep(sleeps)) { request ->
            when {
                request.url.contains("/context/refresh") ->
                    CloudResponse(200, refreshJson("ctx-1", 300.0).toByteArray(), null, nowMillis)
                request.url.contains("/activities/activity-detail-17") -> {
                    detailReads += 1
                    if (detailReads <= 2) {
                        // Both the read and its retry time out: the replica
                        // is still starting, and each timeout charges the
                        // transport's whole request timeout.
                        nowMillis += 60_000
                        throw SocketTimeoutException("Read timed out")
                    }
                    CloudResponse(200, activityDetailItemJson(17, 1).toByteArray(), null, null)
                }
                else -> throw AssertionError("unexpected ${request.url}")
            }
        }
        // The screen hears "waking", not "offline": the detail pane shows the
        // waking notice instead of "No connection".
        expectFailure<CloudSession.Failure.Waking> { session.activityDetail(17) }
        assertEquals("one try and one retry, no more", 2, detailReads)
        assertEquals("one cold-start pause", listOf(3_000L), sleeps)
        // Re-opening the ride inside the waking gate costs no request.
        expectFailure<CloudSession.Failure.Waking> { session.activityDetail(17) }
        assertEquals(2, detailReads)
        // The rider pulls the pane: only a cold start's gate may be lifted,
        // so the next open goes out now.
        session.retryNowIfWaking()
        assertNotNull(session.activityDetail(17))
        assertEquals(3, detailReads)
        // A waking read says nothing about the credential: no strike.
        assertEquals(CloudSession.DeviceState.paired, session.deviceState)
    }

    @Test
    fun aRefusedConnectionOnAStreamReadIsOfflineNotWaking() = runTest {
        // The other arm of the same classification: a refused connection is
        // the network, so it neither retries nor sets a waking gate.
        val sleeps = mutableListOf<Long>()
        makePairedSession(sleep = chargingSleep(sleeps)) { request ->
            when {
                request.url.contains("/context/refresh") ->
                    CloudResponse(200, refreshJson("ctx-1", 300.0).toByteArray(), null, nowMillis)
                request.url.contains("/activities/stream-17") ->
                    throw ConnectException("Connection refused")
                else -> throw AssertionError("unexpected ${request.url}")
            }
        }
        expectFailure<CloudSession.Failure.Offline> { session.activityStreams(17) }
        assertEquals(
            "no retry on a refused connection",
            1,
            transport.requests.count { it.url.contains("/activities/stream-17") },
        )
        assertEquals("and no cold-start pause", emptyList<Long>(), sleeps)
    }

    // MARK: - JSON builders

    private fun pairingJson(expiresIn: Double = 300.0): String =
        """{"device_credential":"cred-1","device_subscription_key":"sub-1","device_signature_algorithm":"ecdsa-p256-sha256","device_capabilities":["read"],"signing_namespace":"$signingNamespace","reader_context":"ctx-1","expires_in":$expiresIn}"""

    private fun refreshJson(context: String, expiresIn: Double): String =
        """{"reader_context":"$context","expires_in":$expiresIn}"""

    private fun collectionJson(items: List<CloudItem>, revision: Int, nextCursor: String?): String {
        val itemsJson = items.joinToString(",") { it.toJson().toJson() }
        val cursorJson = nextCursor?.let { "\"$it\"" } ?: "null"
        return """{"items":[$itemsJson],"revision":$revision,"next_cursor":$cursorJson}"""
    }

    private fun profileItem(revision: Int): CloudItem = objectItem("profile", revision)

    private fun objectItem(id: String, revision: Int): CloudItem = CloudItem.fromJson(
        JsonValue.parse("""{"id":"$id","kind":"profile","revision":$revision,"data":{"ftp":250}}"""),
    )

    private fun activityItem(revision: Int): CloudItem = CloudItem.fromJson(
        JsonValue.parse(
            """{"id":"activity-17","kind":"activity","revision":$revision,"data":{"id":17,"start_time":"2026-01-02T18:04:00","duration_s":3600}}""",
        ),
    )

    private fun activityTombstone(revision: Int): CloudItem = CloudItem.fromJson(
        JsonValue.parse(
            """{"id":"activity-17","kind":"activity","revision":$revision,"deleted":true,"data":{}}""",
        ),
    )

    private fun activityDetailItemJson(id: Int, revision: Int): String =
        """{"id":"activity-detail-$id","kind":"activity_detail","revision":$revision,"data":{"id":$id,"start_time":"2026-01-02T18:04:00","duration_s":3600,"distance_m":32100.5,"avg_power":211,"np":225,"if_":0.9,"tss":81.0,"rpe":6}}"""

    private fun activityStreamItemJson(id: Int): String =
        """{"id":"stream-$id","kind":"stream","revision":1,"data":{"streams":{"time":[0,1],"power":[180,205]}}}"""
}

/**
 * A suspend-aware `assertThrows`: [block] must fail with a [T]. JUnit's
 * `assertThrows` takes a non-suspend thunk, which cannot call the session's
 * suspend methods.
 */
private suspend inline fun <reified T : Throwable> expectFailure(crossinline block: suspend () -> Unit): T {
    try {
        block()
    } catch (e: Throwable) {
        if (e is T) return e
        throw e
    }
    throw AssertionError("expected ${T::class.java.simpleName}, but the call completed")
}

/** A transport that records every request and answers from a scripted function. */
private class FakeTransport(private val responder: suspend (CloudRequest) -> CloudResponse) : CloudTransport {
    val requests = mutableListOf<CloudRequest>()

    override suspend fun send(request: CloudRequest): CloudResponse {
        requests += request
        return responder(request)
    }
}
