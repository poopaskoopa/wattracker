package com.wattracker.android.screens.settings

import com.wattracker.android.cloud.BackendSelection
import com.wattracker.android.cloud.CloudDevice
import com.wattracker.android.cloud.DataSource
import com.wattracker.android.cloud.DeviceKeyStore
import com.wattracker.android.cloud.LocalCredentials
import com.wattracker.android.cloud.RemoveDeviceResult
import com.wattracker.android.cloud.SelectionGuard
import com.wattracker.android.cloud.StoreHealth
import com.wattracker.android.cloud.applyPostPairSelection
import com.wattracker.android.cloud.resolveBackend
import kotlinx.coroutines.CompletableDeferred
import kotlinx.coroutines.CoroutineScope
import kotlinx.coroutines.Deferred
import kotlinx.coroutines.ExperimentalCoroutinesApi
import kotlinx.coroutines.Job
import kotlinx.coroutines.NonCancellable
import kotlinx.coroutines.SupervisorJob
import kotlinx.coroutines.async
import kotlinx.coroutines.cancel
import kotlinx.coroutines.flow.MutableStateFlow
import kotlinx.coroutines.flow.StateFlow
import kotlinx.coroutines.flow.asStateFlow
import kotlinx.coroutines.flow.update
import kotlinx.coroutines.test.UnconfinedTestDispatcher
import kotlinx.coroutines.test.runTest
import kotlinx.coroutines.withContext
import org.junit.Assert.assertEquals
import org.junit.Assert.assertFalse
import org.junit.Assert.assertNotNull
import org.junit.Assert.assertNull
import org.junit.Assert.assertTrue
import org.junit.Test

@OptIn(ExperimentalCoroutinesApi::class)
class SettingsViewModelTest {

    private class FakeSettingsGateway(
        private val appScope: CoroutineScope,
        initialCloudPaired: Boolean = false,
        initialLocalPaired: Boolean = false,
        initialSelection: BackendSelection = BackendSelection.Automatic,
    ) : SettingsGateway {
        val guard = SelectionGuard()
        var cloudPaired = initialCloudPaired
        var localPaired = initialLocalPaired
        var cloudProfileName: String? = if (initialCloudPaired) "Rider" else null
        var currentCredentialId: String? = if (initialCloudPaired) "cred-1" else null
        var localCredentials: LocalCredentials? = if (initialLocalPaired) {
            LocalCredentials("http://10.0.2.2:8000", "tok-1", username = "Desktop")
        } else {
            null
        }
        var registeredDevices: List<CloudDevice> = if (initialCloudPaired) {
            listOf(
                CloudDevice(
                    credentialId = "cred-1",
                    label = "Phone",
                    capabilities = listOf("read"),
                    createdAt = 1000.0,
                    lastSeenAt = 1000.0,
                    revoked = false,
                    isSelf = true,
                ),
            )
        } else {
            emptyList()
        }

        val selectionFlow = MutableStateFlow(BackendSelection.Automatic)
        private val _activeSourceFlow = MutableStateFlow(DataSource.Cloud)
        override val activeSourceFlow: StateFlow<DataSource> = _activeSourceFlow.asStateFlow()

        private val _accountStateVersionFlow = MutableStateFlow(0L)
        override val accountStateVersionFlow: StateFlow<Long> = _accountStateVersionFlow.asStateFlow()

        var cloudPairGate: CompletableDeferred<Unit>? = null
        var localPairGate: CompletableDeferred<Unit>? = null
        var removeCloudResult: RemoveDeviceResult = RemoveDeviceResult.ServerRevoked

        init {
            if (initialSelection != BackendSelection.Automatic) {
                setSelection(initialSelection)
            } else {
                refreshBackend()
            }
        }

        override suspend fun loadSnapshot(): SettingsSnapshot = SettingsSnapshot(
            isCloudPaired = cloudPaired,
            isLocalPaired = localPaired,
            cloudProfileName = cloudProfileName,
            currentCredentialId = currentCredentialId,
            localCredentials = localCredentials,
            registeredDevices = registeredDevices,
            keyKind = DeviceKeyStore.KeyKind.TEE,
            credentialStoreHealth = StoreHealth.Durable,
        )

        override fun setSelection(selection: BackendSelection) {
            val snap = guard.set(selection) { selectionFlow.value = it }
            applySelection(snap)
        }

        private fun refreshBackend() {
            val snap = guard.snapshot()
            if (snap.second.isOverride) return
            applySelection(snap)
        }

        private fun applySelection(snap: Pair<Int, BackendSelection>) {
            guard.dropIfStale(snap) { selection ->
                _activeSourceFlow.value = resolveBackend(selection, cloudPaired, localPaired)
            }
        }

        override fun startCloudPair(code: String, label: String?): Deferred<Unit> {
            val beforePair = guard.snapshot()
            return appScope.async {
                cloudPairGate?.await()
                withContext(NonCancellable) {
                    cloudPaired = true
                    cloudProfileName = "Cloud Rider"
                    currentCredentialId = "cred-new"
                    registeredDevices = listOf(
                        CloudDevice(
                            credentialId = "cred-new",
                            label = label,
                            capabilities = listOf("read"),
                            createdAt = 2000.0,
                            lastSeenAt = 2000.0,
                            revoked = false,
                            isSelf = true,
                        ),
                    )
                    applyPostPairSelection(
                        guard = guard,
                        beforePair = beforePair,
                        paired = BackendSelection.Cloud,
                        onSelected = { selectionFlow.value = it },
                        onResolve = ::applySelection,
                        onPreserved = ::refreshBackend,
                    )
                    _accountStateVersionFlow.update { it + 1 }
                }
            }
        }

        override fun startLocalPair(serverUrl: String, token: String): Deferred<LocalCredentials> {
            val beforePair = guard.snapshot()
            return appScope.async {
                localPairGate?.await()
                val creds = LocalCredentials(serverUrl = serverUrl, token = token, username = "Desktop Rider")
                withContext(NonCancellable) {
                    localPaired = true
                    localCredentials = creds
                    applyPostPairSelection(
                        guard = guard,
                        beforePair = beforePair,
                        paired = BackendSelection.Local,
                        onSelected = { selectionFlow.value = it },
                        onResolve = ::applySelection,
                        onPreserved = ::refreshBackend,
                    )
                    _accountStateVersionFlow.update { it + 1 }
                }
                creds
            }
        }

        override fun startCloudRemove(): Deferred<RemoveDeviceResult> = appScope.async {
            val result = removeCloudResult
            if (result !is RemoveDeviceResult.Failed) {
                cloudPaired = false
                cloudProfileName = null
                currentCredentialId = null
                registeredDevices = emptyList()
                refreshBackend()
                _accountStateVersionFlow.update { it + 1 }
            }
            result
        }

        override fun startLocalRemove(): Deferred<Unit> = appScope.async {
            localPaired = false
            localCredentials = null
            refreshBackend()
            _accountStateVersionFlow.update { it + 1 }
        }
    }

    @Test
    fun cloudPairingSurvivesRotationWhileSuspendedAndOverridesExplicitLocalSelection() = runTest(UnconfinedTestDispatcher()) {
        val appScope = CoroutineScope(SupervisorJob(coroutineContext[Job]) + UnconfinedTestDispatcher())
        val gateway = FakeSettingsGateway(
            appScope = appScope,
            initialCloudPaired = false,
            initialLocalPaired = true,
            initialSelection = BackendSelection.Local,
        )
        val pairGate = CompletableDeferred<Unit>()
        gateway.cloudPairGate = pairGate

        val screenScopeBeforeRotation = CoroutineScope(SupervisorJob() + UnconfinedTestDispatcher())
        val vmBefore = SettingsViewModel(gateway, defaultLabel = "Pixel", coroutineScope = screenScopeBeforeRotation)
        vmBefore.refresh()
        assertEquals(DataSource.Local, vmBefore.uiState.value.activeSource)
        assertFalse(vmBefore.uiState.value.isCloudPaired)

        vmBefore.selectViewSource(DataSource.Cloud)
        vmBefore.onCloudCodeChange("ABCD-EFGH-JKMN")
        vmBefore.pairCloud()
        assertTrue(vmBefore.uiState.value.isCloudPairing)

        // Simulate rotation destroying the previous screen scope while pairing is suspended.
        screenScopeBeforeRotation.cancel()

        val screenScopeAfterRotation = CoroutineScope(SupervisorJob() + UnconfinedTestDispatcher())
        val vmAfter = SettingsViewModel(gateway, defaultLabel = "Pixel", coroutineScope = screenScopeAfterRotation)
        vmAfter.refresh()
        assertFalse(vmAfter.uiState.value.isCloudPaired)
        assertEquals(DataSource.Local, vmAfter.uiState.value.activeSource)

        // Resume suspended pairing after rotation.
        pairGate.complete(Unit)

        assertTrue("cloud credentials must be saved", gateway.cloudPaired)
        assertEquals(
            "explicit Local override must switch to Cloud after Cloud pairing succeeds",
            BackendSelection.Cloud,
            gateway.selectionFlow.value,
        )
        assertEquals(DataSource.Cloud, gateway.activeSourceFlow.value)
        assertTrue(
            "recreated Settings screen must refresh when suspended pairing finishes",
            vmAfter.uiState.value.isCloudPaired,
        )
        assertEquals(DataSource.Cloud, vmAfter.uiState.value.activeSource)
        assertEquals("Cloud Rider", vmAfter.uiState.value.cloudProfileName)

        screenScopeAfterRotation.cancel()
        appScope.cancel()
    }

    @Test
    fun localPairingSurvivesRotationWhileSuspendedAndOverridesExplicitCloudSelection() = runTest(UnconfinedTestDispatcher()) {
        val appScope = CoroutineScope(SupervisorJob(coroutineContext[Job]) + UnconfinedTestDispatcher())
        val gateway = FakeSettingsGateway(
            appScope = appScope,
            initialCloudPaired = true,
            initialLocalPaired = false,
            initialSelection = BackendSelection.Cloud,
        )
        val pairGate = CompletableDeferred<Unit>()
        gateway.localPairGate = pairGate

        val screenScopeBeforeRotation = CoroutineScope(SupervisorJob() + UnconfinedTestDispatcher())
        val vmBefore = SettingsViewModel(gateway, coroutineScope = screenScopeBeforeRotation)
        vmBefore.refresh()
        assertEquals(DataSource.Cloud, vmBefore.uiState.value.activeSource)

        vmBefore.selectViewSource(DataSource.Local)
        vmBefore.onLocalUrlChange("http://10.0.2.2:8000")
        vmBefore.onLocalTokenChange("secret-token")
        vmBefore.pairLocal()
        assertTrue(vmBefore.uiState.value.isLocalPairing)

        // Simulate rotation destroying the previous screen scope while pairing is suspended.
        screenScopeBeforeRotation.cancel()

        val screenScopeAfterRotation = CoroutineScope(SupervisorJob() + UnconfinedTestDispatcher())
        val vmAfter = SettingsViewModel(gateway, coroutineScope = screenScopeAfterRotation)
        vmAfter.refresh()
        assertFalse(vmAfter.uiState.value.isLocalPaired)
        assertEquals(DataSource.Cloud, vmAfter.uiState.value.activeSource)

        // Resume suspended pairing after rotation.
        pairGate.complete(Unit)

        assertTrue("local credentials must be saved", gateway.localPaired)
        assertEquals(
            "explicit Cloud override must switch to Local after Local pairing succeeds",
            BackendSelection.Local,
            gateway.selectionFlow.value,
        )
        assertEquals(DataSource.Local, gateway.activeSourceFlow.value)
        assertTrue(
            "recreated Settings screen must refresh when suspended local pairing finishes",
            vmAfter.uiState.value.isLocalPaired,
        )
        assertEquals(DataSource.Local, vmAfter.uiState.value.activeSource)
        assertEquals("http://10.0.2.2:8000", vmAfter.uiState.value.localCredentials?.serverUrl)

        screenScopeAfterRotation.cancel()
        appScope.cancel()
    }

    @Test
    fun cloudPairingPreservesNewerUserSelectionMadeWhileSuspended() = runTest(UnconfinedTestDispatcher()) {
        val appScope = CoroutineScope(SupervisorJob(coroutineContext[Job]) + UnconfinedTestDispatcher())
        val gateway = FakeSettingsGateway(
            appScope = appScope,
            initialCloudPaired = false,
            initialLocalPaired = true,
            initialSelection = BackendSelection.Automatic,
        )
        val pairGate = CompletableDeferred<Unit>()
        gateway.cloudPairGate = pairGate

        val scopeBefore = CoroutineScope(SupervisorJob() + UnconfinedTestDispatcher())
        val vmBefore = SettingsViewModel(gateway, coroutineScope = scopeBefore)
        vmBefore.refresh()
        vmBefore.selectViewSource(DataSource.Cloud)
        vmBefore.onCloudCodeChange("ABCD-EFGH-JKMN")
        vmBefore.pairCloud()

        // Rotate while cloud pairing is suspended, then user explicitly selects Local.
        scopeBefore.cancel()
        val scopeAfter = CoroutineScope(SupervisorJob() + UnconfinedTestDispatcher())
        val vmAfter = SettingsViewModel(gateway, coroutineScope = scopeAfter)
        vmAfter.refresh()
        vmAfter.setActiveSource(DataSource.Local)
        assertEquals(BackendSelection.Local, gateway.selectionFlow.value)

        // Cloud pairing now finishes.
        pairGate.complete(Unit)

        assertTrue("cloud pairing still completes and refreshes Settings", vmAfter.uiState.value.isCloudPaired)
        assertEquals(
            "newer user selection made while pairing was suspended must be preserved",
            BackendSelection.Local,
            gateway.selectionFlow.value,
        )
        assertEquals(DataSource.Local, vmAfter.uiState.value.activeSource)

        scopeAfter.cancel()
        appScope.cancel()
    }

    @Test
    fun localPairingPreservesNewerUserSelectionMadeWhileSuspended() = runTest(UnconfinedTestDispatcher()) {
        val appScope = CoroutineScope(SupervisorJob(coroutineContext[Job]) + UnconfinedTestDispatcher())
        val gateway = FakeSettingsGateway(
            appScope = appScope,
            initialCloudPaired = true,
            initialLocalPaired = false,
            initialSelection = BackendSelection.Automatic,
        )
        val pairGate = CompletableDeferred<Unit>()
        gateway.localPairGate = pairGate

        val scopeBefore = CoroutineScope(SupervisorJob() + UnconfinedTestDispatcher())
        val vmBefore = SettingsViewModel(gateway, coroutineScope = scopeBefore)
        vmBefore.refresh()
        vmBefore.selectViewSource(DataSource.Local)
        vmBefore.onLocalUrlChange("http://10.0.2.2:8000")
        vmBefore.onLocalTokenChange("secret-token")
        vmBefore.pairLocal()

        // Rotate while local pairing is suspended, then user explicitly selects Cloud.
        scopeBefore.cancel()
        val scopeAfter = CoroutineScope(SupervisorJob() + UnconfinedTestDispatcher())
        val vmAfter = SettingsViewModel(gateway, coroutineScope = scopeAfter)
        vmAfter.refresh()
        vmAfter.setActiveSource(DataSource.Cloud)
        assertEquals(BackendSelection.Cloud, gateway.selectionFlow.value)

        // Local pairing now finishes.
        pairGate.complete(Unit)

        assertTrue("local pairing still completes and refreshes Settings", vmAfter.uiState.value.isLocalPaired)
        assertEquals(
            "newer user selection made while pairing was suspended must be preserved",
            BackendSelection.Cloud,
            gateway.selectionFlow.value,
        )
        assertEquals(DataSource.Cloud, vmAfter.uiState.value.activeSource)

        scopeAfter.cancel()
        appScope.cancel()
    }

    @Test
    fun survivingViewModelKeepsProgressAcrossRotationRefreshAndResetsOnCompletion() = runTest(UnconfinedTestDispatcher()) {
        val appScope = CoroutineScope(SupervisorJob(coroutineContext[Job]) + UnconfinedTestDispatcher())
        val gateway = FakeSettingsGateway(
            appScope = appScope,
            initialCloudPaired = false,
            initialLocalPaired = true,
            initialSelection = BackendSelection.Local,
        )
        val pairGate = CompletableDeferred<Unit>()
        gateway.cloudPairGate = pairGate

        val vmScope = CoroutineScope(SupervisorJob() + UnconfinedTestDispatcher())
        val vm = SettingsViewModel(gateway, defaultLabel = "Pixel", coroutineScope = vmScope)
        vm.refresh()
        vm.selectViewSource(DataSource.Cloud)
        vm.onCloudCodeChange("ABCD-EFGH-JKMN")
        vm.pairCloud()

        // Activity rotation re-runs LaunchedEffect(viewModel) -> refresh() on the surviving VM.
        vm.refresh()
        assertFalse(vm.uiState.value.isLoading)
        assertTrue(vm.uiState.value.isCloudPairing)
        assertEquals(DataSource.Cloud, vm.uiState.value.viewSource)

        pairGate.complete(Unit)

        assertFalse(vm.uiState.value.isCloudPairing)
        assertTrue(vm.uiState.value.isCloudPaired)
        assertEquals(DataSource.Cloud, vm.uiState.value.activeSource)
        assertEquals("", vm.uiState.value.cloudCodeInput)
        assertEquals("Pixel", vm.uiState.value.cloudLabelInput)
        assertNull(vm.uiState.value.globalNotice)

        vmScope.cancel()
        appScope.cancel()
    }

    @Test
    fun failedPairingLeavesBackendSelectionUnchangedAndShowsError() = runTest(UnconfinedTestDispatcher()) {
        val appScope = CoroutineScope(SupervisorJob(coroutineContext[Job]) + UnconfinedTestDispatcher())
        val gateway = FakeSettingsGateway(
            appScope = appScope,
            initialCloudPaired = false,
            initialLocalPaired = true,
            initialSelection = BackendSelection.Local,
        )
        val pairGate = CompletableDeferred<Unit>()
        gateway.cloudPairGate = pairGate

        val vmScope = CoroutineScope(SupervisorJob() + UnconfinedTestDispatcher())
        val vm = SettingsViewModel(gateway, coroutineScope = vmScope)
        vm.refresh()
        vm.selectViewSource(DataSource.Cloud)
        vm.onCloudCodeChange("ABCD-EFGH-JKMN")
        vm.pairCloud()

        pairGate.completeExceptionally(IllegalStateException("network down"))

        assertFalse(vm.uiState.value.isCloudPairing)
        assertFalse(vm.uiState.value.isCloudPaired)
        assertNotNull(vm.uiState.value.cloudPairError)
        assertEquals(BackendSelection.Local, gateway.selectionFlow.value)
        assertEquals(DataSource.Local, vm.uiState.value.activeSource)

        vmScope.cancel()
        appScope.cancel()
    }
}
