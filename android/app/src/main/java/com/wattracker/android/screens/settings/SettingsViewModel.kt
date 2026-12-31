package com.wattracker.android.screens.settings

import android.content.Context
import androidx.lifecycle.ViewModel
import androidx.lifecycle.viewModelScope
import com.wattracker.android.WatTrackerApp
import com.wattracker.android.cloud.BackendSelection
import com.wattracker.android.cloud.CloudDevice
import com.wattracker.android.cloud.CloudKind
import com.wattracker.android.cloud.CloudPayload
import com.wattracker.android.cloud.CloudRoute
import com.wattracker.android.cloud.DataSource
import com.wattracker.android.cloud.DeviceKeyStore
import com.wattracker.android.cloud.LocalCredentials
import com.wattracker.android.cloud.LocalPairingFailureMessage
import com.wattracker.android.cloud.PairingCode
import com.wattracker.android.cloud.PairingFailureMessage
import com.wattracker.android.cloud.RemoveDeviceFailureMessage
import com.wattracker.android.cloud.RemoveDeviceResult
import com.wattracker.android.cloud.StoreHealth
import kotlinx.coroutines.CancellationException
import kotlinx.coroutines.CoroutineScope
import kotlinx.coroutines.Deferred
import kotlinx.coroutines.Job
import kotlinx.coroutines.flow.MutableStateFlow
import kotlinx.coroutines.flow.StateFlow
import kotlinx.coroutines.flow.asStateFlow
import kotlinx.coroutines.flow.update
import kotlinx.coroutines.launch

enum class SettingsNotice {
    CloudRemoveLocalFallback,
}

data class SettingsSnapshot(
    val isCloudPaired: Boolean,
    val isLocalPaired: Boolean,
    val cloudProfileName: String?,
    val currentCredentialId: String?,
    val localCredentials: LocalCredentials?,
    val registeredDevices: List<CloudDevice>,
    val keyKind: DeviceKeyStore.KeyKind?,
    val credentialStoreHealth: StoreHealth,
)

data class SettingsUiState(
    val activeSource: DataSource = DataSource.Cloud,
    val viewSource: DataSource = DataSource.Cloud,
    val isLoading: Boolean = true,
    val isCloudPaired: Boolean = false,
    val isLocalPaired: Boolean = false,
    val cloudProfileName: String? = null,
    val currentCredentialId: String? = null,
    val localCredentials: LocalCredentials? = null,
    val registeredDevices: List<CloudDevice> = emptyList(),
    val keyKind: DeviceKeyStore.KeyKind? = null,
    val credentialStoreHealth: StoreHealth = StoreHealth.Durable,
    val globalNotice: SettingsNotice? = null,
    val cloudCodeInput: String = "",
    val cloudLabelInput: String = "",
    val isCloudPairing: Boolean = false,
    val cloudPairError: String? = null,
    val isCloudRemoving: Boolean = false,
    val cloudRemoveError: String? = null,
    val localUrlInput: String = "",
    val localTokenInput: String = "",
    val isLocalPairing: Boolean = false,
    val localPairError: String? = null,
    val isLocalRemoving: Boolean = false,
    val localRemoveFailed: Boolean = false,
)

interface SettingsGateway {
    val activeSourceFlow: StateFlow<DataSource>
    val accountStateVersionFlow: StateFlow<Long>
    suspend fun loadSnapshot(): SettingsSnapshot
    fun setSelection(selection: BackendSelection)
    fun startCloudPair(code: String, label: String?): Deferred<Unit>
    fun startLocalPair(serverUrl: String, token: String): Deferred<LocalCredentials>
    fun startCloudRemove(): Deferred<RemoveDeviceResult>
    fun startLocalRemove(): Deferred<Unit>
}

class WatTrackerAppSettingsGateway(
    private val appContext: Context,
) : SettingsGateway {
    override val activeSourceFlow: StateFlow<DataSource>
        get() = WatTrackerApp.dataSourceFlow

    override val accountStateVersionFlow: StateFlow<Long>
        get() = WatTrackerApp.accountStateVersionFlow

    override suspend fun loadSnapshot(): SettingsSnapshot {
        // A cloud this launch could not build is reported by null, not by an
        // exception: the desktop half of this screen still has to load, and
        // the reason belongs to `cloudStartFailure`, not here.
        val s = WatTrackerApp.cloudSessionOrNull(appContext)
        val lc = WatTrackerApp.localClient(appContext)
        val isCloudPaired = s?.isPaired == true
        val isLocalPaired = lc.isPaired
        val localCreds = lc.credentials

        val cloudProfileName: String?
        val currentCredentialId: String?
        val registeredDevices: List<CloudDevice>
        if (s != null && s.isPaired) {
            val cachedProfile = s.cached(CloudRoute.Profile)
            val profileItem = cachedProfile?.items?.firstOrNull { it.kind == CloudKind.Profile }
            val profile = (profileItem?.payload as? CloudPayload.Profile)?.value
            cloudProfileName = profile?.displayName
            currentCredentialId = WatTrackerApp.currentCredentialId
            registeredDevices = WatTrackerApp.listCloudDevices(appContext)
        } else {
            cloudProfileName = null
            currentCredentialId = null
            registeredDevices = emptyList()
        }

        return SettingsSnapshot(
            isCloudPaired = isCloudPaired,
            isLocalPaired = isLocalPaired,
            cloudProfileName = cloudProfileName,
            currentCredentialId = currentCredentialId,
            localCredentials = localCreds,
            registeredDevices = registeredDevices,
            keyKind = WatTrackerApp.keyKind,
            credentialStoreHealth = WatTrackerApp.credentialStoreHealth,
        )
    }

    override fun setSelection(selection: BackendSelection) {
        WatTrackerApp.setSelection(appContext, selection)
    }

    override fun startCloudPair(code: String, label: String?): Deferred<Unit> =
        WatTrackerApp.startCloudPair(appContext, code, label)

    override fun startLocalPair(serverUrl: String, token: String): Deferred<LocalCredentials> =
        WatTrackerApp.startLocalPair(appContext, serverUrl, token)

    override fun startCloudRemove(): Deferred<RemoveDeviceResult> =
        WatTrackerApp.startCloudRemove(appContext)

    override fun startLocalRemove(): Deferred<Unit> =
        WatTrackerApp.startLocalRemove(appContext)
}

/**
 * ViewModel for the Settings screen.
 *
 * Survives configuration changes so pairing and removal progress, notices,
 * errors, and form fields remain intact across rotation. Backend mutations
 * themselves run on the app scope via [SettingsGateway] so credentials,
 * post-pair backend selection, and Settings refreshes still complete even if
 * the screen or ViewModel is recreated while an operation is suspended (#588).
 */
class SettingsViewModel(
    private val gateway: SettingsGateway,
    private val defaultLabel: String = "",
    private val coroutineScope: CoroutineScope? = null,
) : ViewModel() {

    private val scope: CoroutineScope
        get() = coroutineScope ?: viewModelScope

    private val _uiState = MutableStateFlow(
        SettingsUiState(
            activeSource = gateway.activeSourceFlow.value,
            viewSource = gateway.activeSourceFlow.value,
            cloudLabelInput = defaultLabel,
        ),
    )
    val uiState: StateFlow<SettingsUiState> = _uiState.asStateFlow()

    private var hasLoaded = false
    private var refreshJob: Job? = null
    private var lastSeenVersion = gateway.accountStateVersionFlow.value

    init {
        scope.launch {
            gateway.activeSourceFlow.collect { source ->
                _uiState.update { it.copy(activeSource = source) }
            }
        }
        scope.launch {
            gateway.accountStateVersionFlow.collect { version ->
                if (version != lastSeenVersion) {
                    lastSeenVersion = version
                    refresh()
                }
            }
        }
    }

    fun refresh() {
        refreshJob?.cancel()
        refreshJob = scope.launch {
            if (!hasLoaded) {
                _uiState.update { it.copy(isLoading = true) }
            }
            try {
                val snapshot = gateway.loadSnapshot()
                hasLoaded = true
                _uiState.update {
                    it.copy(
                        isLoading = false,
                        isCloudPaired = snapshot.isCloudPaired,
                        isLocalPaired = snapshot.isLocalPaired,
                        cloudProfileName = snapshot.cloudProfileName,
                        currentCredentialId = snapshot.currentCredentialId,
                        localCredentials = snapshot.localCredentials,
                        registeredDevices = snapshot.registeredDevices,
                        keyKind = snapshot.keyKind,
                        credentialStoreHealth = snapshot.credentialStoreHealth,
                    )
                }
            } catch (e: CancellationException) {
                throw e
            } catch (_: Exception) {
                // Keep standing UI state on refresh error.
                _uiState.update { it.copy(isLoading = false) }
            }
        }
    }

    fun selectViewSource(source: DataSource) {
        _uiState.update { it.copy(viewSource = source) }
    }

    fun setActiveSource(source: DataSource) {
        gateway.setSelection(BackendSelection.of(source))
        refresh()
    }

    fun onCloudCodeChange(input: String) {
        val raw = input.uppercase()
        val formatted = PairingCode.grouped(raw) ?: raw
        _uiState.update { it.copy(cloudCodeInput = formatted) }
    }

    fun onCloudLabelChange(input: String) {
        _uiState.update { it.copy(cloudLabelInput = input) }
    }

    fun pairCloud() {
        val current = _uiState.value
        if (current.isCloudPairing) return
        val canonical = PairingCode.normalized(current.cloudCodeInput)
        if (canonical == null) {
            _uiState.update { it.copy(cloudPairError = "Check the pairing code characters and length.") }
            return
        }
        val label = current.cloudLabelInput.ifBlank { null }
        _uiState.update { it.copy(isCloudPairing = true, cloudPairError = null) }
        val deferred = gateway.startCloudPair(canonical, label)
        scope.launch {
            try {
                deferred.await()
                lastSeenVersion = gateway.accountStateVersionFlow.value
                _uiState.update {
                    it.copy(
                        globalNotice = null,
                        cloudCodeInput = "",
                        cloudLabelInput = defaultLabel,
                        cloudPairError = null,
                    )
                }
                refresh()
            } catch (e: CancellationException) {
                throw e
            } catch (e: Exception) {
                _uiState.update { it.copy(cloudPairError = PairingFailureMessage.text(e)) }
            } finally {
                _uiState.update { it.copy(isCloudPairing = false) }
            }
        }
    }

    fun removeCloudDevice() {
        if (_uiState.value.isCloudRemoving) return
        _uiState.update { it.copy(isCloudRemoving = true, cloudRemoveError = null) }
        val deferred = gateway.startCloudRemove()
        scope.launch {
            try {
                when (val result = deferred.await()) {
                    is RemoveDeviceResult.ServerRevoked -> {
                        lastSeenVersion = gateway.accountStateVersionFlow.value
                        _uiState.update { it.copy(globalNotice = null) }
                        refresh()
                    }
                    is RemoveDeviceResult.LocalFallback -> {
                        lastSeenVersion = gateway.accountStateVersionFlow.value
                        _uiState.update { it.copy(globalNotice = SettingsNotice.CloudRemoveLocalFallback) }
                        refresh()
                    }
                    is RemoveDeviceResult.Failed -> {
                        _uiState.update { it.copy(cloudRemoveError = result.message) }
                    }
                }
            } catch (e: CancellationException) {
                throw e
            } catch (e: Exception) {
                _uiState.update { it.copy(cloudRemoveError = RemoveDeviceFailureMessage.text(e)) }
            } finally {
                _uiState.update { it.copy(isCloudRemoving = false) }
            }
        }
    }

    fun onLocalUrlChange(input: String) {
        _uiState.update { it.copy(localUrlInput = input) }
    }

    fun onLocalTokenChange(input: String) {
        _uiState.update { it.copy(localTokenInput = input) }
    }

    fun pairLocal() {
        val current = _uiState.value
        if (current.isLocalPairing) return
        _uiState.update { it.copy(isLocalPairing = true, localPairError = null) }
        val deferred = gateway.startLocalPair(current.localUrlInput, current.localTokenInput)
        scope.launch {
            try {
                deferred.await()
                lastSeenVersion = gateway.accountStateVersionFlow.value
                _uiState.update {
                    it.copy(
                        globalNotice = null,
                        localUrlInput = "",
                        localTokenInput = "",
                        localPairError = null,
                    )
                }
                refresh()
            } catch (e: CancellationException) {
                throw e
            } catch (e: Exception) {
                _uiState.update { it.copy(localPairError = LocalPairingFailureMessage.text(e)) }
            } finally {
                _uiState.update { it.copy(isLocalPairing = false) }
            }
        }
    }

    fun removeLocalDevice() {
        if (_uiState.value.isLocalRemoving) return
        _uiState.update { it.copy(isLocalRemoving = true, localRemoveFailed = false) }
        val deferred = gateway.startLocalRemove()
        scope.launch {
            try {
                deferred.await()
                lastSeenVersion = gateway.accountStateVersionFlow.value
                _uiState.update { it.copy(globalNotice = null) }
                refresh()
            } catch (e: CancellationException) {
                throw e
            } catch (_: Exception) {
                _uiState.update { it.copy(localRemoveFailed = true) }
            } finally {
                _uiState.update { it.copy(isLocalRemoving = false) }
            }
        }
    }
}
