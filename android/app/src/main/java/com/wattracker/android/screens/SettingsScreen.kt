package com.wattracker.android.screens

import android.os.Build
import androidx.compose.foundation.background
import androidx.compose.foundation.border
import androidx.compose.foundation.clickable
import androidx.compose.foundation.layout.Arrangement
import androidx.compose.foundation.layout.Box
import androidx.compose.foundation.layout.Column
import androidx.compose.foundation.layout.Row
import androidx.compose.foundation.layout.Spacer
import androidx.compose.foundation.layout.fillMaxWidth
import androidx.compose.foundation.layout.height
import androidx.compose.foundation.layout.padding
import androidx.compose.foundation.layout.width
import androidx.compose.foundation.shape.RoundedCornerShape
import androidx.compose.foundation.text.KeyboardOptions
import androidx.compose.material3.Button
import androidx.compose.material3.ButtonDefaults
import androidx.compose.material3.CircularProgressIndicator
import androidx.compose.material3.MaterialTheme
import androidx.compose.material3.OutlinedButton
import androidx.compose.material3.OutlinedTextField
import androidx.compose.material3.OutlinedTextFieldDefaults
import androidx.compose.material3.Text
import androidx.compose.runtime.Composable
import androidx.compose.runtime.LaunchedEffect
import androidx.compose.runtime.collectAsState
import androidx.compose.runtime.getValue
import androidx.compose.runtime.remember
import androidx.compose.ui.Alignment
import androidx.compose.ui.Modifier
import androidx.compose.ui.draw.clip
import androidx.compose.ui.graphics.Color
import androidx.compose.ui.platform.LocalContext
import androidx.compose.ui.res.stringResource
import androidx.compose.ui.text.font.FontFamily
import androidx.compose.ui.text.font.FontWeight
import androidx.compose.ui.text.input.KeyboardType
import androidx.compose.ui.text.input.PasswordVisualTransformation
import androidx.compose.ui.unit.dp
import androidx.lifecycle.ViewModel
import androidx.lifecycle.ViewModelProvider
import androidx.lifecycle.viewmodel.compose.viewModel
import com.wattracker.android.R
import com.wattracker.android.cloud.CloudDevice
import com.wattracker.android.cloud.DataSource
import com.wattracker.android.cloud.DeviceKeyStore
import com.wattracker.android.cloud.LocalCredentials
import com.wattracker.android.cloud.StoreHealth
import com.wattracker.android.screens.settings.SettingsNotice
import com.wattracker.android.screens.settings.SettingsViewModel
import com.wattracker.android.screens.settings.WatTrackerAppSettingsGateway
import com.wattracker.android.shell.Panel
import com.wattracker.android.shell.ScrollableScreenScaffold
import com.wattracker.android.ui.theme.Palette
import java.text.SimpleDateFormat
import java.util.Date
import java.util.Locale

/**
 * Settings (#195): backend pairing (cloud / local), device state, key type.
 */
@Composable
fun SettingsScreen() {
    val context = LocalContext.current
    val appContext = remember(context) { context.applicationContext }
    val factory = remember(appContext) {
        object : ViewModelProvider.Factory {
            @Suppress("UNCHECKED_CAST")
            override fun <T : ViewModel> create(modelClass: Class<T>): T {
                return SettingsViewModel(
                    gateway = WatTrackerAppSettingsGateway(appContext),
                    defaultLabel = defaultDeviceLabel(),
                ) as T
            }
        }
    }
    val viewModel: SettingsViewModel = viewModel(factory = factory)
    val uiState by viewModel.uiState.collectAsState()

    LaunchedEffect(viewModel) {
        viewModel.refresh()
    }

    ScrollableScreenScaffold(
        title = stringResource(R.string.destination_settings),
        subtitle = stringResource(R.string.screen_settings_subtitle),
    ) {
        val noticeText = when (uiState.globalNotice) {
            SettingsNotice.CloudRemoveLocalFallback ->
                stringResource(R.string.settings_cloud_remove_fallback_notice)
            null -> null
        }
        if (noticeText != null) {
            Box(
                modifier = Modifier
                    .fillMaxWidth()
                    .background(Palette.accent.copy(alpha = 0.15f), RoundedCornerShape(8.dp))
                    .border(1.dp, Palette.accent, RoundedCornerShape(8.dp))
                    .padding(12.dp),
            ) {
                Text(
                    text = noticeText,
                    style = MaterialTheme.typography.bodySmall,
                    color = Palette.accent,
                )
            }
        }

        if (uiState.isLoading) {
            Box(modifier = Modifier.fillMaxWidth().padding(16.dp), contentAlignment = Alignment.Center) {
                CircularProgressIndicator(color = Palette.accent)
            }
        } else {
            BackendSelector(
                viewSource = uiState.viewSource,
                activeSource = uiState.activeSource,
                onViewSourceSelected = viewModel::selectViewSource,
                onSetActiveSource = viewModel::setActiveSource,
            )

            Spacer(modifier = Modifier.height(4.dp))

            if (uiState.viewSource == DataSource.Cloud) {
                CloudBackendPanel(
                    isPaired = uiState.isCloudPaired,
                    profileName = uiState.cloudProfileName,
                    registeredDevices = uiState.registeredDevices,
                    currentCredentialId = uiState.currentCredentialId,
                    keyKind = uiState.keyKind,
                    credentialStoreHealth = uiState.credentialStoreHealth,
                    codeInput = uiState.cloudCodeInput,
                    labelInput = uiState.cloudLabelInput,
                    isPairing = uiState.isCloudPairing,
                    pairError = uiState.cloudPairError,
                    isRemoving = uiState.isCloudRemoving,
                    removeError = uiState.cloudRemoveError,
                    onCodeChange = viewModel::onCloudCodeChange,
                    onLabelChange = viewModel::onCloudLabelChange,
                    onPair = viewModel::pairCloud,
                    onRemove = viewModel::removeCloudDevice,
                )
            } else {
                LocalBackendPanel(
                    isPaired = uiState.isLocalPaired,
                    credentials = uiState.localCredentials,
                    urlInput = uiState.localUrlInput,
                    tokenInput = uiState.localTokenInput,
                    isPairing = uiState.isLocalPairing,
                    pairError = uiState.localPairError,
                    isRemoving = uiState.isLocalRemoving,
                    removeFailed = uiState.localRemoveFailed,
                    onUrlChange = viewModel::onLocalUrlChange,
                    onTokenChange = viewModel::onLocalTokenChange,
                    onPair = viewModel::pairLocal,
                    onRemove = viewModel::removeLocalDevice,
                )
            }
        }
    }
}

@Composable
private fun BackendSelector(
    viewSource: DataSource,
    activeSource: DataSource,
    onViewSourceSelected: (DataSource) -> Unit,
    onSetActiveSource: (DataSource) -> Unit,
) {
    Panel {
        Row(
            modifier = Modifier.fillMaxWidth(),
            horizontalArrangement = Arrangement.SpaceBetween,
            verticalAlignment = Alignment.CenterVertically,
        ) {
            Text(
                text = stringResource(R.string.settings_backend_title),
                style = MaterialTheme.typography.titleMedium,
                color = Palette.textBright,
                fontWeight = FontWeight.SemiBold,
            )
            if (viewSource == activeSource) {
                Box(
                    modifier = Modifier
                        .background(Palette.accent.copy(alpha = 0.2f), RoundedCornerShape(4.dp))
                        .padding(horizontal = 8.dp, vertical = 4.dp),
                ) {
                    Text(
                        text = stringResource(R.string.settings_active_badge),
                        style = MaterialTheme.typography.labelSmall,
                        color = Palette.accent,
                        fontWeight = FontWeight.Bold,
                    )
                }
            } else {
                OutlinedButton(
                    onClick = { onSetActiveSource(viewSource) },
                    colors = ButtonDefaults.outlinedButtonColors(contentColor = Palette.accent),
                    modifier = Modifier.height(32.dp),
                ) {
                    Text(stringResource(R.string.settings_set_active), style = MaterialTheme.typography.labelSmall)
                }
            }
        }
        Spacer(modifier = Modifier.height(8.dp))
        Row(
            modifier = Modifier
                .fillMaxWidth()
                .background(Palette.surfaceInset, RoundedCornerShape(8.dp))
                .padding(4.dp),
        ) {
            SelectorTab(
                title = stringResource(R.string.settings_tab_cloud),
                selected = viewSource == DataSource.Cloud,
                modifier = Modifier.weight(1f),
                onClick = { onViewSourceSelected(DataSource.Cloud) },
            )
            SelectorTab(
                title = stringResource(R.string.settings_tab_local),
                selected = viewSource == DataSource.Local,
                modifier = Modifier.weight(1f),
                onClick = { onViewSourceSelected(DataSource.Local) },
            )
        }
    }
}

@Composable
private fun SelectorTab(
    title: String,
    selected: Boolean,
    modifier: Modifier = Modifier,
    onClick: () -> Unit,
) {
    Box(
        modifier = modifier
            .clip(RoundedCornerShape(6.dp))
            .background(if (selected) Palette.panel else Color.Transparent)
            .clickable(onClick = onClick)
            .padding(vertical = 10.dp),
        contentAlignment = Alignment.Center,
    ) {
        Text(
            text = title,
            style = MaterialTheme.typography.labelMedium,
            fontWeight = if (selected) FontWeight.Bold else FontWeight.Normal,
            color = if (selected) Palette.accent else Palette.muted,
        )
    }
}

@Composable
private fun CloudBackendPanel(
    isPaired: Boolean,
    profileName: String?,
    registeredDevices: List<CloudDevice>,
    currentCredentialId: String?,
    keyKind: DeviceKeyStore.KeyKind?,
    credentialStoreHealth: StoreHealth,
    codeInput: String,
    labelInput: String,
    isPairing: Boolean,
    pairError: String?,
    isRemoving: Boolean,
    removeError: String?,
    onCodeChange: (String) -> Unit,
    onLabelChange: (String) -> Unit,
    onPair: () -> Unit,
    onRemove: () -> Unit,
) {
    if (isPaired) {
        Panel {
            Text(
                text = stringResource(R.string.settings_cloud_paired_title),
                style = MaterialTheme.typography.titleMedium,
                color = Palette.ok,
                fontWeight = FontWeight.Bold,
            )
            Spacer(modifier = Modifier.height(8.dp))

            if (profileName != null) {
                Text(
                    text = "Rider: $profileName",
                    style = MaterialTheme.typography.bodyMedium,
                    fontWeight = FontWeight.SemiBold,
                    color = Palette.textBright,
                )
            }

            val keyKindStr = when (keyKind) {
                DeviceKeyStore.KeyKind.StrongBox -> "StrongBox Hardware Key"
                DeviceKeyStore.KeyKind.TEE -> "TEE Hardware Key"
                DeviceKeyStore.KeyKind.Software -> "Software Key (Fallback)"
                null -> "Keystore P-256"
            }

            Text(
                text = "Signing Key: $keyKindStr",
                style = MaterialTheme.typography.bodyMedium,
                color = Palette.text,
            )
            val currentDevice = registeredDevices.firstOrNull { it.credentialId == currentCredentialId }
            if (currentDevice?.createdAt != null) {
                val pairedDateStr = remember(currentDevice.createdAt) {
                    val df = SimpleDateFormat("yyyy-MM-dd HH:mm", Locale.getDefault())
                    df.format(Date((currentDevice.createdAt * 1000).toLong()))
                }
                Text(
                    text = stringResource(R.string.settings_paired_at, pairedDateStr),
                    style = MaterialTheme.typography.bodySmall,
                    color = Palette.muted,
                )
            }
            Text(
                text = "Capabilities: Read-only",
                style = MaterialTheme.typography.bodySmall,
                color = Palette.muted,
            )

            Spacer(modifier = Modifier.height(16.dp))

            if (removeError != null) {
                Text(
                    text = removeError,
                    style = MaterialTheme.typography.bodySmall,
                    color = Palette.alert,
                    modifier = Modifier.padding(bottom = 8.dp),
                )
            }

            Button(
                onClick = onRemove,
                enabled = !isRemoving,
                colors = ButtonDefaults.buttonColors(containerColor = Palette.alert, contentColor = Palette.onAccent),
            ) {
                Text(if (isRemoving) stringResource(R.string.settings_removing) else stringResource(R.string.settings_remove_device))
            }

            if (registeredDevices.isNotEmpty()) {
                Spacer(modifier = Modifier.height(16.dp))
                Text(
                    text = "Registered Account Devices",
                    style = MaterialTheme.typography.titleSmall,
                    color = Palette.textBright,
                    fontWeight = FontWeight.SemiBold,
                )
                Spacer(modifier = Modifier.height(6.dp))
                registeredDevices.forEach { dev ->
                    DeviceRow(device = dev, isCurrent = dev.credentialId == currentCredentialId)
                }
            }
        }
    } else {
        Panel {
            Text(
                text = stringResource(R.string.settings_cloud_unpaired_title),
                style = MaterialTheme.typography.titleMedium,
                color = Palette.textBright,
                fontWeight = FontWeight.Bold,
            )
            Text(
                text = stringResource(R.string.settings_cloud_unpaired_sub),
                style = MaterialTheme.typography.bodySmall,
                color = Palette.muted,
            )

            // Two storage failures, two different things the rider can do about
            // them: one store cannot save a pairing at all, the other is holding
            // one it can no longer read and pairing again replaces it (#457).
            // Unread is neither of those: nothing is known to be wrong and the
            // file may open on the next attempt, so there is no warning to give.
            val storeWarning = when (credentialStoreHealth) {
                StoreHealth.Unavailable -> R.string.settings_cloud_store_unavailable_warning
                StoreHealth.UnreadableVault -> R.string.settings_cloud_vault_unreadable_warning
                StoreHealth.Unread -> null
                StoreHealth.Durable -> null
            }
            if (storeWarning != null) {
                Spacer(modifier = Modifier.height(8.dp))
                Box(
                    modifier = Modifier
                        .fillMaxWidth()
                        .background(Palette.alert.copy(alpha = 0.15f), RoundedCornerShape(8.dp))
                        .border(1.dp, Palette.alert, RoundedCornerShape(8.dp))
                        .padding(12.dp),
                ) {
                    Text(
                        text = stringResource(storeWarning),
                        style = MaterialTheme.typography.bodySmall,
                        color = Palette.alert,
                    )
                }
            }

            Spacer(modifier = Modifier.height(12.dp))

            OutlinedTextField(
                value = codeInput,
                onValueChange = onCodeChange,
                label = { Text(stringResource(R.string.settings_code_label)) },
                singleLine = true,
                modifier = Modifier.fillMaxWidth(),
                colors = customTextFieldColors(),
            )

            Spacer(modifier = Modifier.height(8.dp))

            OutlinedTextField(
                value = labelInput,
                onValueChange = onLabelChange,
                label = { Text(stringResource(R.string.settings_device_label)) },
                singleLine = true,
                modifier = Modifier.fillMaxWidth(),
                colors = customTextFieldColors(),
            )

            if (pairError != null) {
                Spacer(modifier = Modifier.height(8.dp))
                Text(
                    text = pairError,
                    style = MaterialTheme.typography.bodySmall,
                    color = Palette.alert,
                )
            }

            Spacer(modifier = Modifier.height(12.dp))

            Button(
                onClick = onPair,
                enabled = !isPairing && codeInput.isNotBlank(),
                colors = ButtonDefaults.buttonColors(containerColor = Palette.accent, contentColor = Palette.onAccent),
            ) {
                if (isPairing) {
                    CircularProgressIndicator(modifier = Modifier.width(16.dp), color = Palette.onAccent, strokeWidth = 2.dp)
                    Spacer(modifier = Modifier.width(8.dp))
                    Text(stringResource(R.string.settings_pairing))
                } else {
                    Text(stringResource(R.string.settings_pair_button))
                }
            }
        }
    }
}

@Composable
private fun LocalBackendPanel(
    isPaired: Boolean,
    credentials: LocalCredentials?,
    urlInput: String,
    tokenInput: String,
    isPairing: Boolean,
    pairError: String?,
    isRemoving: Boolean,
    removeFailed: Boolean,
    onUrlChange: (String) -> Unit,
    onTokenChange: (String) -> Unit,
    onPair: () -> Unit,
    onRemove: () -> Unit,
) {
    if (isPaired && credentials != null) {
        Panel {
            Text(
                text = stringResource(R.string.settings_local_paired_title),
                style = MaterialTheme.typography.titleMedium,
                color = Palette.ok,
                fontWeight = FontWeight.Bold,
            )
            Spacer(modifier = Modifier.height(8.dp))

            Text(
                text = "Server Address: ${credentials.serverUrl}",
                style = MaterialTheme.typography.bodyMedium,
                color = Palette.text,
            )
            if (credentials.username != null) {
                Text(
                    text = "Rider: ${credentials.username}",
                    style = MaterialTheme.typography.bodySmall,
                    color = Palette.muted,
                )
            }

            val pairedDateStr = remember(credentials.pairedAtMillis) {
                val df = SimpleDateFormat("yyyy-MM-dd HH:mm", Locale.getDefault())
                df.format(Date(credentials.pairedAtMillis))
            }
            Text(
                text = stringResource(R.string.settings_paired_at, pairedDateStr),
                style = MaterialTheme.typography.bodySmall,
                color = Palette.muted,
            )

            Spacer(modifier = Modifier.height(16.dp))

            if (removeFailed) {
                Text(
                    text = stringResource(R.string.settings_local_remove_failed),
                    style = MaterialTheme.typography.bodySmall,
                    color = Palette.alert,
                    modifier = Modifier.padding(bottom = 8.dp),
                )
            }

            Button(
                onClick = onRemove,
                enabled = !isRemoving,
                colors = ButtonDefaults.buttonColors(containerColor = Palette.alert, contentColor = Palette.onAccent),
            ) {
                Text(if (isRemoving) stringResource(R.string.settings_removing) else stringResource(R.string.settings_remove_device))
            }

            Spacer(modifier = Modifier.height(8.dp))
            Text(
                text = stringResource(R.string.settings_local_revoke_notice),
                style = MaterialTheme.typography.labelSmall,
                color = Palette.muted,
            )
        }
    } else {
        Panel {
            Text(
                text = stringResource(R.string.settings_local_unpaired_title),
                style = MaterialTheme.typography.titleMedium,
                color = Palette.textBright,
                fontWeight = FontWeight.Bold,
            )
            Text(
                text = stringResource(R.string.settings_local_unpaired_sub),
                style = MaterialTheme.typography.bodySmall,
                color = Palette.muted,
            )

            Spacer(modifier = Modifier.height(12.dp))

            OutlinedTextField(
                value = urlInput,
                onValueChange = onUrlChange,
                label = { Text(stringResource(R.string.settings_server_url_label)) },
                singleLine = true,
                modifier = Modifier.fillMaxWidth(),
                colors = customTextFieldColors(),
            )

            Spacer(modifier = Modifier.height(8.dp))

            OutlinedTextField(
                value = tokenInput,
                onValueChange = onTokenChange,
                label = { Text(stringResource(R.string.settings_token_label)) },
                singleLine = true,
                modifier = Modifier.fillMaxWidth(),
                colors = customTextFieldColors(),
                keyboardOptions = KeyboardOptions(
                    keyboardType = KeyboardType.Password,
                    autoCorrectEnabled = false,
                ),
                visualTransformation = PasswordVisualTransformation(),
            )

            if (pairError != null) {
                Spacer(modifier = Modifier.height(8.dp))
                Text(
                    text = pairError,
                    style = MaterialTheme.typography.bodySmall,
                    color = Palette.alert,
                )
            }

            Spacer(modifier = Modifier.height(12.dp))

            Button(
                onClick = onPair,
                enabled = !isPairing && urlInput.isNotBlank() && tokenInput.isNotBlank(),
                colors = ButtonDefaults.buttonColors(containerColor = Palette.accent, contentColor = Palette.onAccent),
            ) {
                if (isPairing) {
                    CircularProgressIndicator(modifier = Modifier.width(16.dp), color = Palette.onAccent, strokeWidth = 2.dp)
                    Spacer(modifier = Modifier.width(8.dp))
                    Text(stringResource(R.string.settings_connecting))
                } else {
                    Text(stringResource(R.string.settings_pair_local_button))
                }
            }
        }
    }
}

@Composable
private fun DeviceRow(device: CloudDevice, isCurrent: Boolean) {
    Row(
        modifier = Modifier
            .fillMaxWidth()
            .padding(vertical = 4.dp)
            .background(Palette.surfaceInset, RoundedCornerShape(6.dp))
            .padding(8.dp),
        horizontalArrangement = Arrangement.SpaceBetween,
        verticalAlignment = Alignment.CenterVertically,
    ) {
        Column {
            Row(verticalAlignment = Alignment.CenterVertically) {
                Text(
                    text = device.label ?: device.credentialId.take(12),
                    style = MaterialTheme.typography.bodyMedium,
                    fontWeight = FontWeight.SemiBold,
                    color = Palette.textBright,
                )
                if (isCurrent) {
                    Spacer(modifier = Modifier.width(6.dp))
                    Text(
                        text = "(THIS DEVICE)",
                        style = MaterialTheme.typography.labelSmall,
                        color = Palette.accent,
                        fontWeight = FontWeight.Bold,
                    )
                }
            }
            Text(
                text = "ID: ${device.credentialId.take(8)}...",
                style = MaterialTheme.typography.labelSmall,
                fontFamily = FontFamily.Monospace,
                color = Palette.muted,
            )
        }
        if (device.revoked) {
            Box(
                modifier = Modifier
                    .background(Palette.alert.copy(alpha = 0.2f), RoundedCornerShape(4.dp))
                    .padding(horizontal = 6.dp, vertical = 2.dp),
            ) {
                Text(
                    text = "REVOKED",
                    style = MaterialTheme.typography.labelSmall,
                    color = Palette.alert,
                    fontWeight = FontWeight.Bold,
                )
            }
        } else {
            Box(
                modifier = Modifier
                    .background(Palette.ok.copy(alpha = 0.2f), RoundedCornerShape(4.dp))
                    .padding(horizontal = 6.dp, vertical = 2.dp),
            ) {
                Text(
                    text = "ACTIVE",
                    style = MaterialTheme.typography.labelSmall,
                    color = Palette.ok,
                    fontWeight = FontWeight.Bold,
                )
            }
        }
    }
}

@Composable
private fun customTextFieldColors() = OutlinedTextFieldDefaults.colors(
    focusedBorderColor = Palette.accent,
    unfocusedBorderColor = Palette.surfaceBorder,
    focusedLabelColor = Palette.accent,
    unfocusedLabelColor = Palette.muted,
    focusedTextColor = Palette.textBright,
    unfocusedTextColor = Palette.text,
    cursorColor = Palette.accent,
    focusedContainerColor = Palette.surfaceInset,
    unfocusedContainerColor = Palette.surfaceInset,
)

private fun defaultDeviceLabel(): String {
    val model = Build.MODEL
    val manufacturer = Build.MANUFACTURER
    return if (model.startsWith(manufacturer, ignoreCase = true)) {
        model.replaceFirstChar { it.uppercase() }
    } else {
        "${manufacturer.replaceFirstChar { it.uppercase() }} $model"
    }
}
