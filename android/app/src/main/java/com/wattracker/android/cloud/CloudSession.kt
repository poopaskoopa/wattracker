package com.wattracker.android.cloud

import java.io.EOFException
import java.io.IOException
import java.net.ConnectException
import java.net.SocketException
import java.net.SocketTimeoutException
import javax.net.ssl.SSLException
import kotlin.math.abs
import kotlin.math.max
import kotlin.math.min
import kotlin.math.pow
import kotlinx.coroutines.CancellationException
import kotlinx.coroutines.CompletableDeferred
import kotlinx.coroutines.Dispatchers
import kotlinx.coroutines.NonCancellable
import kotlinx.coroutines.delay
import kotlinx.coroutines.sync.Mutex
import kotlinx.coroutines.sync.withLock
import kotlinx.coroutines.withContext
import kotlin.time.Duration.Companion.milliseconds

/** A route's objects as the app should render them right now. */
data class CloudSnapshot(
    val route: CloudRoute,
    val revision: Int,
    val items: List<CloudItem>,
    val source: Source,
    /** Epoch millis when these objects were read (or last stored, for `.cache`). */
    val asOf: Long,
) {
    enum class Source {
        network,

        /** The network attempt failed or was refused; this is last-known data. */
        cache,
    }
}

/**
 * The token lifecycle, the offline cache, and the one place that decides this
 * device is gone.
 *
 * The iOS version is an `actor`; the interesting states are all concurrent
 * ones: five screens asking for data at launch, a token that expires between
 * two of them, a refresh that must happen once for all five. Kotlin's answer
 * is a [Mutex] for the state plus a shared [CompletableDeferred] for the one
 * in-flight refresh: the mutex is held only while reading or writing state,
 * and every network call and every blocking store access (Room,
 * the credential vault) runs with it released -- the network on
 * `Dispatchers.IO` in the client, the stores via [onIo] -- so concurrent
 * callers overlap instead of queuing behind a page walk.
 *
 * The read app scales to zero, so the first request after an idle spell
 * meets a sleeping server. That is not a failure: it is ridden out -- one
 * retry after [coldStartRetryDelay], then a flat [coldStartBackoff] gate
 * labelled "waking" -- instead of earning the escalating backoff a refusal
 * earns, and it never counts toward the two-strike removal.
 *
 * The disk writes are generation-stamped: the cache refuses a write from an
 * identity older than one already committed, so a read that is still in flight
 * cannot put a wiped device's objects back after a removal or re-pairing.
 */
class CloudSession(
    private val client: CloudClient,
    private val credentials: DeviceCredentialStore,
    private val cache: SnapshotCache,
    private val removalGate: RemovalGate = InMemoryRemovalGate(),
    private val clock: () -> Long = { System.currentTimeMillis() },
    private val random: () -> Double = { Math.random() },
    private val sleep: suspend (Long) -> Unit = { delay(it.milliseconds) },
) : ReadSession {

    // MARK: - State

    enum class DeviceState { unpaired, paired, removed }

    /**
     * A failure the state machine surfaced. These are classes, not singletons:
     * one shared instance across every throw and thread would share a stack
     * trace and a suppressed-exception list, and these cross a lot of callers.
     */
    sealed class Failure(message: String) : Exception(message) {
        class NotPaired : Failure("This device is not paired yet")
        class DeviceRemoved : Failure("This device was removed")
        class Offline : Failure("No connection")
        class Throttled(val retryAfter: Double) :
            Failure("The server asked for ${retryAfter.toInt()}s before the next try")

        /**
         * The read app did not answer in time, twice: it is most likely
         * still starting after scaling to zero. The short flat gate that
         * follows is [coldStartBackoff], and it never escalates.
         */
        // The rider-facing text lives in `dashboard_waking_notice`; this is
        // the internal reason only, so the two do not drift apart.
        class Waking : Failure("The cloud is still waking up")
        class ClockSkew(val seconds: Double) :
            Failure("This device's clock is ${seconds.toInt()}s off the server's")
        class Server(val status: Int) : Failure("HTTP $status")
    }

    /** A reader context and the two facts about it that decide when it is replaced. */
    private data class ReaderToken(val value: String, val generation: Int, val expiresAt: Long)

    // Read by the non-suspend status getters without locking. @Volatile so a
    // getter never blocks behind a network call and sees a coherent value.
    @Volatile private var device: PairedDevice? = null
    @Volatile private var state: DeviceState
    @Volatile private var token: ReaderToken? = null
    @Volatile private var lastSuccessfulRead: Long? = null

    // Everything else is touched only inside the mutex.
    private val mutex = Mutex()
    // @Volatile: [identity] reads it without the lock, and a reader that
    // misses a bump only ever costs itself a walk the session's own checks
    // refuse -- never a stale write or a false removal.
    @Volatile private var lifecycleGeneration = 0
    private var mintCount = 0
    private var nextAttemptAllowedAt: Long? = null
    // Whether [nextAttemptAllowedAt] was set by a cold start rather than by a
    // refusal. Only that kind of gate may be lifted by the rider.
    private var gateIsColdStart = false
    private var consecutiveFailures = 0
    private var consecutiveRejections = 0
    /**
     * A ride's detail or stream payload, kept out of the snapshot cache on
     * purpose: the activities collection stays small and these are fetched
     * only when a ride is opened. Cleared wherever the cache is, because a
     * ride opened under one credential must never be served to the next.
     */
    private data class ActivityObjectCacheEntry(
        val activityId: Int,
        val item: CloudItem,
        val storedAt: Long,
    )

    private val activityObjects = HashMap<String, ActivityObjectCacheEntry>()
    // Least recently used first. Streams are preferred for eviction when the
    // cap is exceeded, because they are the larger payload.
    private val activityObjectLru = ArrayDeque<String>()
    private val activityObjectGenerations = HashMap<Int, Int>()
    private val activityCollectionRevisions = HashMap<Int, Int>()
    private var pendingRefresh: CompletableDeferred<ReaderToken>? = null

    init {
        // Complete an unfinished removal from a prior launch off the main
        // thread. Wipe the cache before the credential, and keep the device
        // removed without loading credentials if the wipe fails again.
        var pendingRemovalFailed = false
        if (removalGate.isPending()) {
            try {
                cache.removeAll(lifecycleGeneration.toLong())
                credentials.clear()
                removalGate.clearPending()
            } catch (_: Exception) {
                try {
                    removalGate.markPending()
                } catch (_: Exception) {
                    // Gate is already pending from the prior launch.
                }
                pendingRemovalFailed = true
            }
        }
        if (pendingRemovalFailed) {
            device = null
            state = DeviceState.removed
        } else {
            val stored = credentials.load()
            device = stored
            state = if (stored == null) DeviceState.unpaired else DeviceState.paired
        }
    }

    // MARK: - What the app asks

    override val deviceState: DeviceState
        get() = state

    override val lastSuccess: Long?
        get() = lastSuccessfulRead

    override val isPaired: Boolean
        get() = device != null

    /**
     * The current lifecycle identity, read without the lock on purpose: a
     * caller deciding whether to join an in-flight load must not block
     * behind a network call. It changes when the credential behind the
     * data is replaced -- pairing, sign-out, removal -- so a load started
     * under an older identity is stale even while it is still running.
     */
    override val identity: Int
        get() = lifecycleGeneration

    /**
     * Whether this backend can be asleep when asked, so a slow first answer
     * is the server waking rather than something wrong. Only the cloud read
     * app scales to zero; the rider's desktop is either up or it is not.
     */
    override val mayBeWaking: Boolean
        get() = true

    /**
     * The rider asked (pull to refresh): lift a backoff that a waking server
     * caused, so the next read goes out now. A backoff the server asked for
     * with 429/503 is not the rider's to shorten and stays in force.
     */
    override suspend fun retryNowIfWaking() {
        mutex.withLock {
            if (!gateIsColdStart) return
            nextAttemptAllowedAt = null
            gateIsColdStart = false
        }
    }

    /**
     * Last-known data, with no network attempt at all.
     *
     * This is what a cold start renders first: the screens have something real
     * on them before the first request is built, and [load] then replaces it
     * with the reconciled result. It reads one small store and cannot fail --
     * an unreadable cache is simply nothing. Suspend so the Room read happens
     * off the caller's (possibly main) thread.
     *
     * Only for the current identity: a sign-out or removal's disk wipe can
     * still be in flight, and the rows on disk then belong to the device
     * that left, not the one that will pair next.
     */
    override suspend fun cached(route: CloudRoute): CloudSnapshot? {
        val (readDevice, readGeneration) = mutex.withLock {
            val dev = device
            if (state != DeviceState.paired || dev == null) return null
            dev to lifecycleGeneration
        }
        val stored = onIo { cache.load(route) } ?: return null
        // The read is off-thread, so a sign-out or re-pair can land in the
        // window between the paired-check above and here (its disk wipe may
        // not have run yet), which would make the rows the departed identity's.
        // Re-check under the lock so the guarantee holds without each caller
        // having to re-read the identity itself.
        return mutex.withLock {
            if (state != DeviceState.paired || device != readDevice || lifecycleGeneration != readGeneration) {
                null
            } else {
                CloudSnapshot(route, stored.revision, stored.items, CloudSnapshot.Source.cache, stored.storedAt)
            }
        }
    }

    /**
     * Redeem a pairing code.
     *
     * A successful pairing is a new identity, so it starts from nothing: the
     * previous device's cached objects are not this one's, their revisions
     * mean nothing against the new credential's scope, and a `removed` state
     * left over from the credential being replaced would be wrong from the
     * first request onward. The generation commits *before* the disk is
     * touched, so a read that captured the old identity is refused by the
     * cache's identity gate; the cache is wiped and the new credential
     * written
     * durably *before* the in-memory state flips, so a crash in between is a
     * cold start rather than a new credential bound to the old checkpoint.
     */
    suspend fun pair(code: String, label: String? = null): PairedDevice {
        val beforeGeneration = mutex.withLock { lifecycleGeneration }
        val result = try {
            client.pair(code, label)
        } catch (e: Failure) {
            throw e
        } catch (e: IOException) {
            throw Failure.Offline()
        }
        val pairing = when (result) {
            is CloudApiResult.Failure -> throw Failure.Server(result.status)
            is CloudApiResult.Success -> result.value
        }
        return withContext(NonCancellable) {
            val newGeneration = mutex.withLock {
                if (lifecycleGeneration != beforeGeneration) throw lifecycleFailure()
                lifecycleGeneration += 1
                lifecycleGeneration
            }
            onIo { cache.removeAll(newGeneration.toLong()) }
            onIo { credentials.save(pairing.device) }
            onIo { removalGate.clearPending() }
            val expiresIn = pairing.expiresIn?.takeIf { it > 0.0 } ?: defaultContextLifetime
            val effectiveExpiresIn = min(expiresIn, maximumContextLifetime)
            mutex.withLock {
                if (lifecycleGeneration != newGeneration) throw lifecycleFailure()
                device = pairing.device
                state = DeviceState.paired
                mintCount += 1
                token = ReaderToken(
                    value = pairing.initialReaderContext,
                    generation = mintCount,
                    expiresAt = now() + (effectiveExpiresIn * 1000).toLong(),
                )
                consecutiveFailures = 0
                consecutiveRejections = 0
                nextAttemptAllowedAt = null
                gateIsColdStart = false
                activityObjects.clear()
                activityObjectLru.clear()
                activityObjectGenerations.clear()
                activityCollectionRevisions.clear()
                pairing.device
            }
        }
    }

    /** Forget this device locally: credential, token and cache. */
    suspend fun signOut() {
        withContext(NonCancellable) {
            val newGeneration = mutex.withLock { signOutState() }
            removeDisk(newGeneration)
        }
    }

    /** Revoke this device on the server and forget it locally. */
    suspend fun removeDevice(): RemoveDeviceResult {
        val (active, generation) = mutex.withLock { activeDevice() to lifecycleGeneration }
        val result = try {
            client.revoke(active.credentialId, active)
        } catch (e: Failure) {
            throw e
        } catch (e: IOException) {
            throw Failure.Offline()
        }
        return when (result) {
            is CloudApiResult.Success -> withContext(NonCancellable) {
                val newGeneration = mutex.withLock {
                    if (lifecycleGeneration != generation) throw lifecycleFailure()
                    signOutState()
                }
                removeDisk(newGeneration)
                RemoveDeviceResult.ServerRevoked
            }
            is CloudApiResult.Failure -> {
                if (removalCompletesLocally(result.status, result.serverDateMillis, now())) {
                    // Complete removal locally only if the session hasn't re-paired mid-flight
                    withContext(NonCancellable) {
                        val newGeneration = mutex.withLock {
                            if (lifecycleGeneration != generation) throw lifecycleFailure()
                            signOutState()
                        }
                        removeDisk(newGeneration)
                        RemoveDeviceResult.LocalFallback
                    }
                } else {
                    throw Failure.Server(result.status)
                }
            }
        }
    }

    /**
     * A route's objects, reconciled with the server where that is possible.
     *
     * Never throws when there is a cache to serve: airplane mode, a 429, a
     * token that cannot be refreshed and a server that is simply down all
     * produce last-known data marked `.cache` rather than an error. The one
     * exceptions are a removed or unpaired device, where continuing to show
     * the rider's data is the outcome being prevented.
     */
    override suspend fun load(route: CloudRoute): CloudSnapshot {
        val (readDevice, readGeneration) = mutex.withLock { activeDevice() to lifecycleGeneration }
        val cached = onIo { cache.load(route) }
        val failure: Exception? = try {
            val snapshot = reconcile(route, cached, readDevice, readGeneration)
            return mutex.withLock {
                validate(readDevice, readGeneration)
                lastSuccessfulRead = now()
                snapshot
            }
        } catch (e: Failure.DeviceRemoved) {
            throw e
        } catch (e: Failure.NotPaired) {
            throw e
        } catch (e: Exception) {
            e
        }
        return mutex.withLock {
            validate(readDevice, readGeneration)
            val stored = cached ?: throw failure!!
            CloudSnapshot(route, stored.revision, stored.items, CloudSnapshot.Source.cache, stored.storedAt)
        }
    }

    /** One ride's detail, fetched on demand and remembered for the session. */
    override suspend fun activityDetail(activityId: Int): ActivityDetail {
        val item = activityObject("activity-detail-$activityId", activityId) { dev, ctx ->
            client.activityDetail(activityId, ctx, dev)
        }
        return (item.payload as? CloudPayload.ActivityDetail)?.value ?: throw Failure.Server(0)
    }

    /** The bounded, downsampled streams, fetched only after detail opens. */
    override suspend fun activityStreams(activityId: Int): ActivityStreams {
        val item = activityObject("stream-$activityId", activityId) { dev, ctx ->
            client.activityStreams(activityId, ctx, dev)
        }
        return (item.payload as? CloudPayload.Stream)?.value ?: throw Failure.Server(0)
    }

    // MARK: - The token

    /** Under the mutex. */
    private fun activeDevice(): PairedDevice {
        if (state == DeviceState.removed) throw Failure.DeviceRemoved()
        if (state != DeviceState.paired) throw Failure.NotPaired()
        return device ?: throw Failure.NotPaired()
    }

    /**
     * A usable reader context, refreshing if one is needed.
     *
     * `after` is how a caller says "the token I just used was rejected". It
     * forces a token minted later than that one, so a refresh that produced the
     * dead token cannot be mistaken for the fix.
     */
    private suspend fun context(after: Int?): ReaderToken {
        while (true) {
            // Fast path and refresh acquisition, under the lock. A caller on the
            // fast path returns here; a caller that starts or joins a refresh
            // gets a decision and does the network with the lock released.
            val decision = mutex.withLock {
                if (state == DeviceState.removed) throw Failure.DeviceRemoved()
                if (device == null) throw Failure.NotPaired()
                val current = token
                if (current != null && isUsable(current, now()) && (after?.let { current.generation > it } ?: true)) {
                    return current
                }
                val allowed = nextAttemptAllowedAt
                if (allowed != null && allowed > now()) throw gated(until = allowed)
                val running = pendingRefresh
                if (running != null && running.isActive) {
                    RefreshDecision.Join(running)
                } else {
                    val started = CompletableDeferred<ReaderToken>()
                    pendingRefresh = started
                    RefreshDecision.Start(started)
                }
            }
            when (decision) {
                is RefreshDecision.Start -> {
                    try {
                        val fresh = performRefresh()
                        decision.deferred.complete(fresh)
                        return fresh
                    } catch (e: CancellationException) {
                        // The starting coroutine was cancelled (its screen
                        // left). Do not hand that cancellation to the waiters:
                        // publish an abort so they retry, and rethrow it only
                        // for ourselves.
                        decision.deferred.completeExceptionally(RefreshAborted())
                        throw e
                    } catch (e: Throwable) {
                        decision.deferred.completeExceptionally(e)
                        throw e
                    } finally {
                        mutex.withLock { if (pendingRefresh === decision.deferred) pendingRefresh = null }
                    }
                }
                is RefreshDecision.Join -> {
                    // Wait with the lock released, then loop and re-check.
                    try {
                        decision.deferred.await()
                    } catch (e: RefreshAborted) {
                        // The starter bailed (cancelled); loop and re-check,
                        // which starts a fresh refresh for the remaining callers.
                    } catch (e: Failure) {
                        throw e
                    }
                }
            }
        }
    }

    private sealed class RefreshDecision {
        class Start(val deferred: CompletableDeferred<ReaderToken>) : RefreshDecision()
        class Join(val deferred: CompletableDeferred<ReaderToken>) : RefreshDecision()
    }

    /** The in-flight refresh's starter was cancelled; waiters retry, not cancel. */
    private class RefreshAborted : Exception("the in-flight refresh was aborted")

    private fun isUsable(token: ReaderToken, now: Long): Boolean {
        val remaining = (token.expiresAt - now) / 1000.0
        return remaining > max(refreshAhead, minimumUsableLifetime)
    }

    /** One signed refresh, and everything that follows from how it went. */
    private suspend fun performRefresh(): ReaderToken {
        val (refreshDevice, refreshGeneration) = mutex.withLock {
            (device ?: throw Failure.NotPaired()) to lifecycleGeneration
        }
        val result = try {
            // The refresh is the first request after every idle spell -- a
            // reader context outlives no scale-down -- so it is the one that
            // meets a sleeping server, and the one that rides it out.
            ridingOutColdStart(firstRequest = true) {
                // The retry lands after the cold-start pause; the identity may
                // have changed in that window (a sign-out or re-pair). Never
                // sign a refresh for a departed device -- the new identity
                // refreshes on its own.
                val gone = mutex.withLock {
                    if (!isCurrent(refreshDevice, refreshGeneration)) lifecycleFailure() else null
                }
                if (gone != null) throw gone
                client.refreshReaderContext(refreshDevice)
            }
        } catch (e: Failure) {
            throw e
        } catch (e: CancellationException) {
            // The caller was cancelled, possibly during the cold-start
            // pause: neither the network nor the server, and it leaves no
            // gate behind.
            throw e
        } catch (e: IOException) {
            // A transport error is the network, not the credential: it must
            // never move this device toward `removed`. A timeout is not even
            // the network: it is the server waking, and gets the short gate.
            // But if the identity changed while the refresh rode out, neither
            // a gate nor a failure may be banked against the departed device:
            // that would gate the new identity's first read.
            val gone = mutex.withLock {
                if (!isCurrent(refreshDevice, refreshGeneration)) lifecycleFailure() else null
            }
            if (gone != null) throw gone
            if (isColdStart(e, firstRequest = true)) {
                throw mutex.withLock { noteColdStart() }
            }
            mutex.withLock { noteFailure(retryAfter = null) }
            throw Failure.Offline()
        }
        // Apply under the lock; the removal's disk wipe happens after, off it,
        // so the lock is never held across the credential/cache writes.
        var removedAt: Int? = null
        try {
            return mutex.withLock {
                if (!isCurrent(refreshDevice, refreshGeneration)) throw lifecycleFailure()
                when (result) {
                    is CloudApiResult.Success -> {
                        consecutiveFailures = 0
                        consecutiveRejections = 0
                        nextAttemptAllowedAt = null
                        gateIsColdStart = false
                        mintCount += 1
                        val fresh = ReaderToken(
                            value = result.value.readerContext,
                            generation = mintCount,
                            expiresAt = now() + (min(result.value.expiresIn, maximumContextLifetime) * 1000).toLong(),
                        )
                        token = fresh
                        fresh
                    }
                    is CloudApiResult.Failure -> {
                        val refusal = refusal(result)
                        if (refusal is Failure.DeviceRemoved) {
                            removedAt = markRemovedState()
                            throw refusal
                        }
                        throw refusal
                    }
                }
            }
        } catch (e: Failure) {
            removedAt?.let { removeDisk(it) }
            throw e
        }
    }

    /**
     * What a refused refresh means: the sharpest question this client has to
     * answer. The read plane answers 404 to every authentication failure
     * deliberately, so this client can never be *told* it was revoked -- it
     * can only observe that a correctly signed request stopped being accepted.
     *
     * So `removed` is inferred, and inferred conservatively:
     *
     * - Only 404 counts (a 403 is a quota refusal, a 401 a gateway).
     * - Twice, with a backoff between, so a deployment mid-restart is absorbed.
     * - Never while the clock is suspect -- including when that cannot be
     *   checked (a 404 with no readable `Date`).
     *
     * This decides the removal and flips the in-memory state; the disk wipe is
     * done by the caller (off the lock) via [removeDisk].
     */
    private fun refusal(result: CloudApiResult.Failure): Failure {
        val status = result.status
        val retryAfter = result.retryAfterSeconds
        val serverDate = result.serverDateMillis
        if (status == 404) {
            if (serverDate == null) {
                noteFailure(retryAfter = null)
                return Failure.Server(status)
            }
            val skew = serverDate / 1000.0 - now() / 1000.0
            if (abs(skew) > clockSkewTolerance) {
                noteFailure(retryAfter = null)
                return Failure.ClockSkew(seconds = skew)
            }
            consecutiveRejections += 1
            if (consecutiveRejections >= rejectionsBeforeRemoval) {
                // The state flip and the disk wipe are done by the caller,
                // which owns the (off-lock) [removeDisk]; this only decides.
                return Failure.DeviceRemoved()
            }
            noteFailure(retryAfter = null)
            return Failure.Server(status)
        }
        noteFailure(retryAfter = retryAfter)
        if (status == 429 || status == 503 || status == 403) {
            return Failure.Throttled(retryAfter ?: pendingDelay())
        }
        return Failure.Server(status)
    }

    /**
     * Wipe cached rider data and credentials off the state lock.
     *
     * Marks the removal pending before touching disk and clears it only after
     * both wipes succeed. Runs under [NonCancellable] so caller cancellation
     * cannot leave credentials on disk while memory already shows removed.
     */
    private suspend fun removeDisk(generation: Int) {
        withContext(NonCancellable) {
            var gateError: Exception? = null
            try {
                onIo { removalGate.markPending() }
            } catch (e: Exception) {
                gateError = e
            }
            var cacheError: Exception? = null
            try {
                onIo { cache.removeAll(generation.toLong()) }
            } catch (e: Exception) {
                cacheError = e
            }
            try {
                onIo { credentials.clear() }
            } catch (e: Exception) {
                if (cacheError != null) e.addSuppressed(cacheError)
                if (gateError != null) e.addSuppressed(gateError)
                throw e
            }
            if (cacheError != null) {
                if (gateError != null) cacheError.addSuppressed(gateError)
                throw cacheError
            }
            if (gateError == null) {
                try {
                    onIo { removalGate.clearPending() }
                } catch (_: Exception) {
                    // Cache and credentials are already gone; next start clears the gate.
                }
            }
        }
    }

    /** Under the mutex; returns the new identity. The disk is wiped by the caller. */
    private fun markRemovedState(): Int {
        lifecycleGeneration += 1
        state = DeviceState.removed
        token = null
        device = null
        lastSuccessfulRead = null
        consecutiveFailures = 0
        consecutiveRejections = 0
        nextAttemptAllowedAt = null
        gateIsColdStart = false
        activityObjects.clear()
        activityObjectLru.clear()
        activityObjectGenerations.clear()
        activityCollectionRevisions.clear()
        return lifecycleGeneration
    }

    /** Under the mutex; returns the new identity. The disk is wiped by the caller. */
    private fun signOutState(): Int {
        lifecycleGeneration += 1
        device = null
        token = null
        state = DeviceState.unpaired
        lastSuccessfulRead = null
        consecutiveFailures = 0
        consecutiveRejections = 0
        nextAttemptAllowedAt = null
        gateIsColdStart = false
        activityObjects.clear()
        activityObjectLru.clear()
        activityObjectGenerations.clear()
        activityCollectionRevisions.clear()
        return lifecycleGeneration
    }

    /**
     * Push the next attempt out. A server `Retry-After` is taken exactly
     * (clamped so a malformed value cannot overflow the arithmetic); otherwise
     * it is exponential with equal jitter (the floor is half the ceiling, not
     * one second -- full jitter's near-zero tail made two-strike removal a coin
     * flip). Never shortens a gate already in force, and always marks the gate
     * the server's: a refusal is a refusal, whatever was gating before, so a
     * rider's pull can no longer lift it.
     */
    private fun noteFailure(retryAfter: Double?) {
        consecutiveFailures += 1
        val raw = if (retryAfter != null) {
            retryAfter
        } else {
            val exponent = min(consecutiveFailures, 8)
            val ceiling = min(maximumBackoff, baseBackoff * 2.0.pow(exponent - 1))
            ceiling / 2 + random() * (ceiling / 2)
        }
        val delay = raw.coerceIn(0.0, maximumBackoffCeiling)
        // Never shorten a gate already in force. Only a request that was in
        // flight when the gate went up can land here, and its answer does not
        // repeal the earlier one: a concurrent 429 must not cut short the gap
        // a 404 strike set before the second strike may be taken, nor the
        // reverse.
        val proposed = now() + (delay * 1000).toLong()
        val existing = nextAttemptAllowedAt
        nextAttemptAllowedAt = if (existing != null && existing > proposed) existing else proposed
        gateIsColdStart = false
    }

    private fun pendingDelay(): Double {
        val allowed = nextAttemptAllowedAt ?: return baseBackoff
        return max((allowed - now()) / 1000.0, 0.0)
    }

    // MARK: - Riding out the cold start

    /**
     * The server did not answer in time, even on the retry.
     *
     * Deliberately none of what [noteFailure] does: no escalation, since a
     * server that is starting is not one that needs to be left alone for
     * five minutes; and -- like every transport error -- no strike toward
     * removal, since a timeout says nothing about the credential.
     *
     * And never weaker than a gate already in force. A collection page's
     * second timeout lands two minutes after it started, long after a
     * concurrent read may have been told `Retry-After` or a refresh may have
     * taken a 404 strike. Relabelling that gate as a cold start's would let
     * [retryNowIfWaking] lift it, so a gate that is not a cold start's is
     * left exactly as it is, and a cold start's is only ever extended.
     *
     * Under the mutex. Returns what the caller should hear: the gate actually
     * in force.
     */
    private fun noteColdStart(): Failure {
        val now = now()
        val proposed = now + (coldStartBackoff * 1000).toLong()
        val existing = nextAttemptAllowedAt
        if (existing != null && existing > now) {
            if (gateIsColdStart) {
                nextAttemptAllowedAt = max(existing, proposed)
            }
        } else {
            nextAttemptAllowedAt = proposed
            gateIsColdStart = true
        }
        return gated(until = nextAttemptAllowedAt ?: proposed)
    }

    /** Under the mutex. */
    private fun gated(until: Long): Failure {
        if (gateIsColdStart) return Failure.Waking()
        return Failure.Throttled((until - now()) / 1000.0)
    }

    /**
     * Whether [e] is how a request to a scaled-to-zero server fails.
     *
     * A timeout, always. A dropped connection only on the first request of a
     * wake -- the refresh -- where the ingress can cut a connection it was
     * holding for a replica that has not come up. A refused connection or an
     * unresolvable host is the network, not the wake. Later in a read a
     * dropped connection is just a dropped connection.
     */
    private fun isColdStart(e: IOException, firstRequest: Boolean): Boolean {
        // A timeout is a timeout wherever it lands -- in a read, on the
        // request's overall deadline, or wrapped by the TLS layer -- so look
        // past the top-level exception, not just at it.
        if (inCauseChain(e) { it is SocketTimeoutException }) return true
        // A dropped connection counts only on the wake's first request (the
        // refresh), where the ingress can cut a connection it was holding for
        // a replica that has not come up. Over HTTPS the reset surfaces as an
        // SSLException, or as the cause of the thrown IOException; a refused
        // connection (ConnectException) is the network, not the wake.
        return firstRequest && inCauseChain(e) { isDroppedConnection(it) }
    }

    private fun isDroppedConnection(t: Throwable): Boolean =
        t is EOFException ||
            (t is SocketException && t !is ConnectException) ||
            t is SSLException

    /** [e] and its causes, to a hop limit so a cyclic cause cannot loop. */
    private fun inCauseChain(e: Throwable, match: (Throwable) -> Boolean): Boolean {
        var current: Throwable? = e
        var hops = 0
        while (current != null && hops < 8) {
            if (match(current)) return true
            current = current.cause
            hops++
        }
        return false
    }

    /**
     * [send], and once more after [coldStartRetryDelay] if it failed the way a
     * waking server fails. Whatever the retry throws is the caller's to
     * classify. A caller cancelled during the pause rethrows its own
     * cancellation and leaves no gate behind.
     */
    private suspend fun <T> ridingOutColdStart(
        firstRequest: Boolean,
        send: suspend () -> T,
    ): T {
        return try {
            send()
        } catch (e: CancellationException) {
            throw e
        } catch (e: IOException) {
            if (!isColdStart(e, firstRequest)) throw e
            // The replica keeps starting after the client gives up, so the
            // retry lands on a warmer server.
            sleep((coldStartRetryDelay * 1000).toLong())
            send()
        }
    }

    private fun isCurrent(device: PairedDevice, lifecycleGeneration: Int): Boolean =
        state == DeviceState.paired && this.device == device && this.lifecycleGeneration == lifecycleGeneration

    private fun lifecycleFailure(): Failure =
        if (state == DeviceState.removed) Failure.DeviceRemoved() else Failure.NotPaired()

    /** Under the mutex. */
    private fun validate(readDevice: PairedDevice, lifecycleGeneration: Int) {
        if (state == DeviceState.removed) throw Failure.DeviceRemoved()
        if (state != DeviceState.paired || this.device != readDevice || this.lifecycleGeneration != lifecycleGeneration) {
            throw Failure.NotPaired()
        }
    }

    // MARK: - Activity-owned objects

    private suspend fun activityObject(
        objectId: String,
        activityId: Int,
        read: suspend (PairedDevice, String) -> CloudApiResult<CloudItem>,
    ): CloudItem {
        val (device, generation) = mutex.withLock { activeDevice() to lifecycleGeneration }
        // A refresh response exposes activity-summary revisions, not
        // independent detail/stream revisions, so generation invalidation is
        // supplemented by the age bound: an edit that changes only an object
        // is eventually observed.
        val cached = mutex.withLock {
            val entry = activityObjects[objectId]
            if (entry != null && now() - entry.storedAt <= activityObjectCacheLifetimeMs) {
                touchActivityObject(objectId)
                entry
            } else {
                null
            }
        }
        cached?.let { return it.item }
        val activityObjectGeneration = mutex.withLock {
            nextAttemptAllowedAt?.let { allowed ->
                if (allowed > now()) throw gated(until = allowed)
            }
            activityObjectGenerations[activityId] ?: 0
        }
        val attempt = context(after = null)
        val result = readActivityObject(read, device, attempt.value)
        return when (result) {
            is CloudApiResult.Success -> storeActivityObject(
                objectId, activityId, result.value, device, generation, activityObjectGeneration,
            )
            is CloudApiResult.Failure -> {
                val status = result.status
                if (status == 429 || status == 503) {
                    val delay = mutex.withLock {
                        noteFailure(retryAfter = result.retryAfterSeconds)
                        result.retryAfterSeconds ?: pendingDelay()
                    }
                    throw Failure.Throttled(delay)
                }
                if (status != 404) throw Failure.Server(status)
                val renewed = context(after = attempt.generation)
                val retry = readActivityObject(read, device, renewed.value)
                when (retry) {
                    is CloudApiResult.Success -> storeActivityObject(
                        objectId, activityId, retry.value, device, generation, activityObjectGeneration,
                    )
                    is CloudApiResult.Failure -> throw Failure.Server(retry.status)
                }
            }
        }
    }

    /**
     * One activity-object read, ridden out and classified the way a
     * collection page's *first* read is: a timeout is the replica still
     * starting -- one retry after [coldStartRetryDelay], then the short
     * waking gate -- so the screen gets "Waking up the cloud…", not "No
     * connection", and a dropped connection this late in a wake is just a
     * dropped connection and stays the network's.
     *
     * One deliberate difference from [page]: this wraps the 404 retry too,
     * because the renewed context's read meets the same sleeping replica.
     * [page] does not ride out its own 404 retry, and that asymmetry is
     * iOS's as well -- its `readAndStoreActivityObject` wraps both attempts
     * while its `page` wraps only the first.
     */
    private suspend fun readActivityObject(
        read: suspend (PairedDevice, String) -> CloudApiResult<CloudItem>,
        device: PairedDevice,
        readerContext: String,
    ): CloudApiResult<CloudItem> =
        try {
            ridingOutColdStart(firstRequest = false) { read(device, readerContext) }
        } catch (e: Failure) {
            throw e
        } catch (e: CancellationException) {
            throw e
        } catch (e: IOException) {
            // The retry also timed out: the server is waking, not failing.
            if (isColdStart(e, firstRequest = false)) {
                throw mutex.withLock { noteColdStart() }
            }
            throw Failure.Offline()
        }

    /** Takes the mutex. A read that raced a newer collection revision is served but not stored. */
    private suspend fun storeActivityObject(
        objectId: String,
        activityId: Int,
        item: CloudItem,
        device: PairedDevice,
        lifecycleGeneration: Int,
        activityObjectGeneration: Int,
    ): CloudItem {
        return mutex.withLock {
            validate(device, lifecycleGeneration)
            if ((activityObjectGenerations[activityId] ?: 0) == activityObjectGeneration) {
                activityObjects[objectId] = ActivityObjectCacheEntry(activityId, item, now())
                touchActivityObject(objectId)
                trimActivityObjectCache(excluding = objectId)
            }
            lastSuccessfulRead = now()
            item
        }
    }

    /** Under the mutex. */
    private fun touchActivityObject(objectId: String) {
        activityObjectLru.remove(objectId)
        activityObjectLru.addLast(objectId)
    }

    /**
     * Under the mutex. Evict least-recently-used first, streams before
     * details, because a stream is the larger payload.
     */
    private fun trimActivityObjectCache(excluding: String) {
        while (activityObjects.size > activityObjectCacheCapacity) {
            val evicted = activityObjectLru.firstOrNull {
                it != excluding && activityObjects[it]?.item?.kind == CloudKind.Stream
            } ?: activityObjectLru.firstOrNull { it != excluding }
                ?: return
            activityObjects.remove(evicted)
            activityObjectLru.remove(evicted)
        }
    }

    /**
     * Under the mutex. A ride whose collection revision advanced (or that was
     * tombstoned) has new detail and stream objects on the server: forget the
     * cached copies so the next open fetches them, and bump the ride's
     * generation so a read that started before the advance is not stored.
     */
    private fun invalidateActivityObjects(received: List<CloudItem>) {
        for (item in received) {
            if (item.kind != CloudKind.Activity) continue
            val activityId = item.id.removePrefix("activity-").toIntOrNull() ?: continue
            val previousRevision = activityCollectionRevisions[activityId]
            val isNewerRevision = item.deleted ||
                previousRevision == null ||
                item.revision > previousRevision
            if (!isNewerRevision) continue
            activityObjectGenerations[activityId] = (activityObjectGenerations[activityId] ?: 0) + 1
            // The recorded revision never goes backwards: a tombstone can
            // carry a lower revision than the one last seen (the iOS
            // session applies the same max).
            activityCollectionRevisions[activityId] = max(previousRevision ?: 0, item.revision)
            val stale = activityObjects.keys.filter { activityObjects[it]?.activityId == activityId }
            for (objectId in stale) {
                activityObjects.remove(objectId)
                activityObjectLru.remove(objectId)
            }
        }
    }

    // MARK: - Reading a collection

    private suspend fun reconcile(
        route: CloudRoute,
        cached: CachedCollection?,
        device: PairedDevice,
        lifecycleGeneration: Int,
    ): CloudSnapshot {
        mutex.withLock {
            nextAttemptAllowedAt?.let { allowed ->
                if (allowed > now()) throw gated(until = allowed)
            }
        }
        // A delta is asked for only where the route serves one AND there is
        // something to be a delta from.
        val since = if (route.servesDeltas) cached?.revision else null
        var cursor: String? = null
        val received = ArrayList<CloudItem>()
        var revision = since ?: 0
        var pages = 0
        do {
            val response = page(route, device, since, cursor)
            mutex.withLock { validate(device, lifecycleGeneration) }
            received.addAll(response.items)
            response.revision?.let { revision = max(revision, it) }
            cursor = response.nextCursor
            pages += 1
        } while (cursor != null && pages < maximumPages)

        val complete = cursor == null
        val merged = merge(received, if (since == null) null else cached)
        // A ride that changed in this walk has new detail/stream objects: the
        // cached copies are stale whether or not the walk completed. The
        // identity check comes first: a removal or re-pair that committed
        // while the walk ran has already cleared the per-ride maps, and this
        // walk's items belong to the previous rider.
        mutex.withLock {
            validate(device, lifecycleGeneration)
            invalidateActivityObjects(received)
        }
        val now = now()
        if (complete) {
            // The write carries the identity this read ran under, so the cache
            // refuses it if a removal or re-pairing committed in the meantime.
            onIo { cache.store(received, revision, route, full = since == null, generation = lifecycleGeneration.toLong()) }
        }
        return CloudSnapshot(
            route = route,
            revision = if (complete) revision else (cached?.revision ?: revision),
            items = merged,
            source = CloudSnapshot.Source.network,
            asOf = now,
        )
    }

    /**
     * One page, with exactly one forced refresh if the reader context was the
     * problem. This path deliberately never counts toward revocation: only the
     * signed refresh, which proves possession of the device key, is allowed to
     * decide that this device is gone. A timeout on the walk is the server
     * waking, and is ridden out the way a refresh's is: once more after
     * [coldStartRetryDelay], then the short flat gate -- never a strike.
     */
    private suspend fun page(
        route: CloudRoute,
        device: PairedDevice,
        since: Int?,
        cursor: String?,
    ): CollectionResponse {
        val attempt = context(after = null)
        val result = try {
            ridingOutColdStart(firstRequest = false) {
                client.collection(route, attempt.value, device, since, cursor)
            }
        } catch (e: Failure) {
            throw e
        } catch (e: CancellationException) {
            throw e
        } catch (e: IOException) {
            // The retry also timed out: the server is waking, not failing.
            if (isColdStart(e, firstRequest = false)) {
                throw mutex.withLock { noteColdStart() }
            }
            throw Failure.Offline()
        }
        return when (result) {
            is CloudApiResult.Success -> result.value
            is CloudApiResult.Failure -> {
                val status = result.status
                if (status == 429 || status == 503) {
                    val delay = mutex.withLock {
                        noteFailure(retryAfter = result.retryAfterSeconds)
                        result.retryAfterSeconds ?: pendingDelay()
                    }
                    throw Failure.Throttled(delay)
                }
                if (status != 404) throw Failure.Server(status)
                val renewed = context(after = attempt.generation)
                val retry = try {
                    client.collection(route, renewed.value, device, since, cursor)
                } catch (e: Failure) {
                    throw e
                } catch (e: IOException) {
                    throw Failure.Offline()
                }
                when (retry) {
                    is CloudApiResult.Success -> retry.value
                    is CloudApiResult.Failure -> throw Failure.Server(retry.status)
                }
            }
        }
    }

    /**
     * Run a blocking store access (Room, the credential vault) off the
     * caller's thread. The session is suspend end to end, so a screen on the
     * main thread never blocks a database or crypto call; only the network
     * also does this (in the transport), and the state mutex is never held
     * across it.
     */
    private suspend fun <T> onIo(block: () -> T): T = withContext(Dispatchers.IO) { block() }

    private fun now(): Long = clock()

    companion object {
        const val defaultContextLifetime: Double = 300.0
        const val refreshAhead: Double = 60.0
        const val minimumUsableLifetime: Double = 15.0
        const val maximumContextLifetime: Double = 300.0
        const val clockSkewTolerance: Double = 240.0
        const val baseBackoff: Double = 30.0
        const val maximumBackoff: Double = 300.0
        /** Upper bound on any backoff, so `delay * 1000` can never overflow. */
        const val maximumBackoffCeiling: Double = 86_400.0
        /**
         * Riding out a cold start.
         *
         * The read app scales to zero, and the first request after an idle
         * spell waits 20-40s (longer just after a redeploy, while the image
         * pulls) for a replica. That request timing out says "the server is
         * waking", not "the server is failing", so it is retried once after
         * this short pause -- the replica keeps starting after the client
         * gives up, so the retry lands on a warmer server -- instead of
         * earning [baseBackoff].
         */
        const val coldStartRetryDelay: Double = 3.0

        /**
         * The gate left after the retry also timed out. Short and flat, never
         * escalating: two minutes of timeouts already passed before it is
         * set, the cache is on screen meanwhile, and the replica is still
         * coming up. It exists only so every screen does not immediately
         * queue another two-minute wait behind the one that just ended.
         */
        const val coldStartBackoff: Double = 10.0

        const val rejectionsBeforeRemoval: Int = 2
        const val maximumPages: Int = 50

        /**
         * The most ride objects (details and streams) held in memory: two
         * per ride, so four rides kept open. Mirrors the iOS session
         * (PR #351, #358).
         */
        const val activityObjectCacheCapacity: Int = 8

        /**
         * A cached detail/stream older than this is refetched: the refresh
         * protocol carries no independent detail/stream revision, so a
         * bounded age is what makes an in-place edit eventually visible.
         * Mirrors the iOS session (PR #358).
         */
        const val activityObjectCacheLifetimeMs: Long = 5 * 60_000L

        /**
         * The #410 removal rule: a refused revoke completes locally only when
         * the refusal is the server's own clock saying it no longer knows
         * this credential.
         *
         * 401 and 404 are indistinguishable by design, and either one with a
         * parseable `Date` within [tolerance] (inclusive) of the device clock
         * is trusted evidence the credential is gone. Every other status
         * (429/503/5xx, 403, 400, 410), a no-response (`status == null`), and
         * a missing or skewed `Date` keep the credential: a transient failure
         * is not evidence the server forgot us, and a clock that disagrees
         * with the server's cannot rule out skew as the cause of the refusal.
         *
         * Pinned by the shared vector: `tests/vectors/removal_decision_v1.json`
         * is read by the Python, Swift and Kotlin
         * (`RemovalDecisionVectorTest`) suites, which check all 23 cases.
         */
        fun removalCompletesLocally(
            status: Int?,
            serverDateMillis: Long?,
            now: Long,
            tolerance: Double = clockSkewTolerance,
        ): Boolean {
            if (status != 401 && status != 404) return false
            val serverDate = serverDateMillis ?: return false
            return Math.abs(now - serverDate) / 1000.0 <= tolerance
        }
    }
}
