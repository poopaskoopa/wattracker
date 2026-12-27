package com.wattracker.android.cloud

/**
 * What the rider asked for, which is not what the app reads.
 *
 * [resolveBackend] turns a selection into the [DataSource] a screen is served
 * from, and only an explicit choice is ever stored. iOS is the reference
 * (`Shell/SessionGate.swift:65-79`): its `Selection` is this enum, and its
 * `manualOverride` is the stored `Cloud` or `Local` half of it.
 *
 * The pairing screen's temporary pick (A1) is deliberately *not* a member here.
 * It is session-local -- iOS's `temporaryOverride` (`:206`, `:541-548`) -- and
 * it changes the resolved backend without a selection and without a write, so
 * pairing on one backend while Automatic is chosen never leaves a preference
 * behind that outlives the screen.
 */
enum class BackendSelection {
    Automatic,
    Cloud,
    Local,
    ;

    /** True when the rider pinned a backend. It is the only thing persisted. */
    val isOverride: Boolean
        get() = this != Automatic

    companion object {
        /**
         * The explicit choice that means "this backend, and only this one".
         *
         * A control that offers only backends cannot name `Automatic`, so the
         * mapping goes one way and lives here rather than in every screen.
         */
        fun of(source: DataSource): BackendSelection = when (source) {
            DataSource.Cloud -> Cloud
            DataSource.Local -> Local
        }
    }
}

/**
 * The backend a launch starts on, with no probe.
 *
 * Automatic prefers the cloud, then a paired desktop, then the cloud again so a
 * first run lands in the cloud pairing flow (`SessionGate.swift:316`). Whether
 * a paired desktop is *reachable* is a different question, and answering it is
 * the probe's job (A2): the desktop is the only backend that can be paired and
 * offline at once, and the 3 s bound is what stops that from holding up a
 * launch.
 */
fun resolveBackend(selection: BackendSelection, cloudPaired: Boolean, localPaired: Boolean): DataSource = when (selection) {
    BackendSelection.Cloud -> DataSource.Cloud
    BackendSelection.Local -> DataSource.Local
    BackendSelection.Automatic -> when {
        cloudPaired -> DataSource.Cloud
        localPaired -> DataSource.Local
        else -> DataSource.Cloud
    }
}

/**
 * What one launch actually learned about one backend's pairing.
 *
 * The three states exist because "not paired" and "could not look" pull in
 * opposite directions. A backend this launch could not inspect is not known to
 * be unpaired, and treating it as such lets one bad launch delete a choice the
 * rider made on a good one.
 */
enum class BackendObservation {
    /** No look was possible: no signing key, so no cloud session; a Keystore that would not open the vault, so no local read. */
    Unknown,

    /** Looked, and found nothing usable: no pairing, or a vault file this installation can never open again. */
    Unpaired,

    Paired,
    ;

    /** Only a seen [Unpaired] is evidence against an override. */
    val contradictsOverride: Boolean
        get() = this == Unpaired
}

/**
 * What this launch may claim about the desktop.
 *
 * [StoreHealth.Unavailable] is the Keystore refusing the vault outright: the
 * in-memory store that stands in never opens the file on disk, so a pairing may
 * be sitting in it unread and nothing about it has been seen.
 * [StoreHealth.Unread] is the same answer for a different reason: the file is
 * there, but this launch could not read it (a transient I/O or provider failure),
 * so again nothing was seen. Neither is evidence against a stored choice.
 * A member this build cannot parse is the same answer with a per-member twist:
 * the file was read and the envelope opened, and the pairing is sitting there --
 * only this build cannot read it, so the launch concluded nothing about that
 * backend. The flag is per member, so a cloud half this build cannot parse does
 * not leave the desktop half unconcluded either.
 * [StoreHealth.UnreadableVault] is the opposite -- the file was opened, and the
 * key behind it is gone -- so the pairing behind it is genuinely gone, and that
 * is a look that says unpaired.
 */
fun observeLocalBackend(
    vaultHealth: StoreHealth,
    paired: Boolean,
    memberUnparsed: Boolean = false,
): BackendObservation = when {
    vaultHealth == StoreHealth.Unavailable -> BackendObservation.Unknown
    // Paired before Unread: a vault with one unparsed member still serves the
    // member that parsed, so a desktop paired from it really is paired.
    paired -> BackendObservation.Paired
    (vaultHealth == StoreHealth.Unread) || memberUnparsed -> BackendObservation.Unknown
    else -> BackendObservation.Unpaired
}

/**
 * What this launch may claim about the cloud.
 *
 * No signing key means no session, and no session means nobody looked:
 * [BackendObservation.Unknown].
 *
 * A built session can still have concluded nothing. The session reads the vault
 * in its constructor, so a Keystore that would not open it ([StoreHealth.Unavailable])
 * or a read that failed ([StoreHealth.Unread]) leaves `isPaired` false without
 * anything having been seen. The cloud binding lives in that same vault, so the
 * vault's health is the cloud's health too -- without this, a Keystore-refused
 * vault would read as a seen-unpaired cloud and delete an explicit `Cloud`
 * override, which is the mistake [observeLocalBackend] exists to avoid.
 * A member this build cannot parse is the same shape: the envelope opened, the
 * pairing is on disk, this build cannot read it.
 *
 * [StoreHealth.UnreadableVault] is deliberately not `Unknown`: the envelope
 * opened and this installation cannot use it, so the pairing behind it is gone.
 * That is a look, and it says unpaired.
 */
fun observeCloudBackend(
    sessionBuilt: Boolean,
    paired: Boolean,
    vaultHealth: StoreHealth,
    memberUnparsed: Boolean = false,
): BackendObservation = when {
    !sessionBuilt -> BackendObservation.Unknown
    vaultHealth == StoreHealth.Unavailable -> BackendObservation.Unknown
    paired -> BackendObservation.Paired
    (vaultHealth == StoreHealth.Unread) || memberUnparsed -> BackendObservation.Unknown
    else -> BackendObservation.Unpaired
}

/**
 * What one launch concludes about the two backends, in the right order.
 *
 * Cloud is observed before local, each against the vault read that produced
 * its paired flag:
 * - On the common path `CloudSession` read the vault once in its constructor
 *   and cached `isPaired`. Its health must come from *that* read, before
 *   [localPaired] can re-read the vault and clear `Unread` on a transient
 *   first-read failure that heals on the second try (finding N2).
 * - For local, [localPaired] may trigger the vault's first read (when
 *   `CloudSession` was never built or its read failed), so [localVaultHealth]
 *   must be read *after* [localPaired] (finding A).
 *
 * The seam takes closures so the ordering is pinned by tests instead of by
 * the caller's argument list, where Kotlin's left-to-right evaluation is easy
 * to get wrong.
 */
data class LaunchObservations(
    val cloud: BackendObservation,
    val local: BackendObservation,
)

fun launchObservations(
    cloudSessionBuilt: Boolean,
    cloudPaired: () -> Boolean,
    cloudVaultHealth: () -> StoreHealth,
    localPaired: () -> Boolean,
    localVaultHealth: () -> StoreHealth,
    cloudMemberUnparsed: () -> Boolean,
    localMemberUnparsed: () -> Boolean,
): LaunchObservations {
    // Cloud first (before localPaired can re-read the vault and clear Unread),
    // then local (health after localPaired so it answers from that read).
    val cloudPairedValue = cloudPaired()
    val cloudHealth = cloudVaultHealth()
    val cloudUnparsed = cloudMemberUnparsed()
    val localPairedValue = localPaired()
    val localHealth = localVaultHealth()
    val localUnparsed = localMemberUnparsed()
    return LaunchObservations(
        cloud = observeCloudBackend(
            sessionBuilt = cloudSessionBuilt,
            paired = cloudPairedValue,
            vaultHealth = cloudHealth,
            memberUnparsed = cloudUnparsed,
        ),
        local = observeLocalBackend(
            vaultHealth = localHealth,
            paired = localPairedValue,
            memberUnparsed = localUnparsed,
        ),
    )
}

/**
 * Whether a stored override may survive startup.
 *
 * An override naming a backend that was *seen* unpaired is dropped, and its
 * preference goes with it (`SessionGate.swift:305-312`): left standing it would
 * pin the app to a pairing screen while the other backend worked. `Automatic`
 * is never dropped -- it names no backend in particular -- and an override
 * naming a backend this launch could not inspect is kept, because nothing ever
 * proved it wrong. A dead Keystore is a bad launch, not a rider's change of
 * mind.
 *
 * The local half follows the same rule, state by state. [BackendObservation.Unknown]
 * when the Keystore refused the vault outright: the in-memory store never opens
 * the file on disk, so a pairing may be sitting in it unread. [BackendObservation.Unpaired]
 * when the vault file was opened and this installation cannot use it -- the key
 * behind it is gone, the pairing with it, and Settings already says so. That one
 * is dropped.
 *
 * This is a startup rule only. At runtime an override stands even when the
 * backend it names is unpaired -- that is the case A2's Cancel exists for, and
 * iOS reaches `.unpaired` with `pairedFallback` set rather than silently
 * switching back (`:434`, `:455-463`).
 */
fun keepOverride(
    selection: BackendSelection,
    cloud: BackendObservation,
    local: BackendObservation,
): Boolean = when (selection) {
    BackendSelection.Automatic -> true
    BackendSelection.Cloud -> !cloud.contradictsOverride
    BackendSelection.Local -> !local.contradictsOverride
}

/**
 * The whole startup decision: what the launch starts on, and whether the stored
 * preference has to be deleted.
 *
 * [keepOverride] alone cannot be pinned from a screen, and the wiring around it
 * -- dropping a kept override anyway, or forgetting to delete one that was
 * dropped -- would stay green. So the two outcomes are decided here, together,
 * and `doInit` only applies them. [deleteStoredPreference] is true exactly when
 * something is stored and is not being kept, which is also the rule for a value
 * this build does not recognise: it can only have been edited by hand, and
 * leaving it would mean re-reading the same garbage every launch.
 */
data class StartupSelection(
    val selection: BackendSelection,
    val deleteStoredPreference: Boolean,
)

fun decideStartupSelection(
    storedName: String?,
    stored: BackendSelection?,
    cloud: BackendObservation,
    local: BackendObservation,
): StartupSelection {
    val kept = stored != null && keepOverride(stored, cloud, local)
    return StartupSelection(
        selection = if (kept) stored else BackendSelection.Automatic,
        // `storedName` is the raw preference, so an unrecognised value -- which
        // parses to a null `stored` -- is deleted rather than re-read forever.
        deleteStoredPreference = storedName != null && !kept,
    )
}

/**
 * The rider's choice and the generation it was made under, one guard.
 *
 * The guard is the single source of truth for the active [BackendSelection]
 * (finding N1); `_selectionFlow` mirrors it from inside the guard's lock.
 * Both [snapshot] and every guarded write ([set], [setIfCurrent], [dropIfStale])
 * run under the same lock so no concurrent [set] can interleave between a
 * generation check and the resulting flow update (findings B and N3).
 */
class SelectionGuard {
    private val lock = Any()
    private var generation = 0
    private var current: BackendSelection = BackendSelection.Automatic

    /** The generation and the selection, read together, never torn. */
    fun snapshot(): Pair<Int, BackendSelection> = synchronized(lock) { generation to current }

    /**
     * Record the rider's choice; everything snapshotted before it is stale.
     *
     * Runs [onSet] under the same lock so flow mirrors cannot reorder against a
     * concurrent write, and returns the post-write snapshot to resolve from.
     */
    fun set(
        selection: BackendSelection,
        onSet: (BackendSelection) -> Unit = {},
    ): Pair<Int, BackendSelection> = synchronized(lock) {
        generation += 1
        current = selection
        onSet(selection)
        generation to current
    }

    /**
     * Record [selection] only if [snapshotted] is still the current generation.
     *
     * Used by startup (`doInit`) so a kept override updates [current] atomically
     * with the staleness check (finding N1). Bumps the generation on success so
     * any earlier snapshot is stale, runs [onApplied] under the lock, and
     * returns the new snapshot; returns null if a newer write already won.
     */
    fun setIfCurrent(
        snapshotted: Pair<Int, BackendSelection>,
        selection: BackendSelection,
        onApplied: (BackendSelection) -> Unit = {},
    ): Pair<Int, BackendSelection>? = synchronized(lock) {
        if (generation != snapshotted.first) return null
        generation += 1
        current = selection
        onApplied(selection)
        generation to current
    }

    /**
     * The guarded write: checks [snapshotted] and runs [resolve] under one lock.
     *
     * Holding the lock across the check and the callback closes the window where
     * a concurrent [set] lands between the check and the `_dataSourceFlow` write
     * (finding N3). Passes [snapshotted]'s selection (which equals [current]
     * while the generation holds).
     */
    fun dropIfStale(
        snapshotted: Pair<Int, BackendSelection>,
        resolve: (BackendSelection) -> Unit,
    ): Boolean = synchronized(lock) {
        if (generation != snapshotted.first) return false
        resolve(snapshotted.second)
        true
    }
}

/**
 * Selects [paired] after pairing succeeds, unless the rider made a newer
 * selection while pairing was in flight.
 *
 * Returns true when [paired] became the active selection, or false when a
 * newer selection won. In the false case, [onPreserved] runs so an `Automatic`
 * choice can re-resolve against the newly paired backend while an explicit
 * override stands untouched.
 */
fun applyPostPairSelection(
    guard: SelectionGuard,
    beforePair: Pair<Int, BackendSelection>,
    paired: BackendSelection,
    onSelected: (BackendSelection) -> Unit,
    onResolve: (Pair<Int, BackendSelection>) -> Unit,
    onPreserved: () -> Unit,
): Boolean {
    val applied = guard.setIfCurrent(beforePair, paired, onSelected)
    if (applied != null) {
        onResolve(applied)
        return true
    }
    onPreserved()
    return false
}

