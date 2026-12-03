package com.wattracker.android.cloud

import org.junit.Assert.assertArrayEquals
import org.junit.Assert.assertEquals
import org.junit.Assert.assertFalse
import org.junit.Assert.assertNotNull
import org.junit.Assert.assertNull
import org.junit.Assert.assertTrue
import org.junit.Rule
import org.junit.Test
import org.junit.rules.TemporaryFolder
import java.io.File
import java.security.InvalidKeyException
import java.security.ProviderException
import java.security.UnrecoverableKeyException
import javax.crypto.Cipher
import javax.crypto.SecretKey
import javax.crypto.spec.GCMParameterSpec
import javax.crypto.spec.SecretKeySpec

/**
 * The credential store's rules, run against the real store with a software AES
 * key and a temp file.
 *
 * What this suite can pin is the store and the envelope's layout: that the file
 * never holds a secret in the clear, that the envelope really is `[IV][body]`
 * and decrypts through the same code path production uses, that a vault this
 * key did not write is refused rather than half-believed, that a refusal is
 * reported through `health` while the file stays put, that "there is no key"
 * and "the vault is bad" stay separate answers and which provider exceptions
 * belong to each, that a read failure is not an empty vault and may not be
 * acted on, that a member this build cannot parse survives a rewrite, that the
 * key is taken before the store exists, driven once, and only replaced when no
 * vault depends on it, that a launch reads the file once, that writes are
 * all-or-nothing, and that a refused write throws.
 *
 * What it cannot pin is the AndroidKeyStore itself -- the non-exportable key,
 * the provider-chosen IV on a real device -- which is device-only and stays a
 * device check (the same split as [DeviceKeyStore], whose JVM coverage is nil
 * for the same reason). The layout below is the same for both: the provider
 * draws the IV, and the cipher writes it in front.
 */
class KeystoreDeviceCredentialStoreTest {

    @get:Rule
    val folder = TemporaryFolder()

    private val device = PairedDevice(
        credentialId = "cred-1",
        signingNamespace = "ns-1",
        subscriptionKey = "sub-SECRET-9f3a",
        capabilities = listOf("read"),
        label = "phone",
    )

    private val local = LocalCredentials(
        serverUrl = "https://desktop.example:8443",
        token = "connector-SECRET-4c71",
        username = "rider",
        pairedAtMillis = 1_700_000_000_000L,
    )

    private fun vaultFile(name: String = "vault"): File = File(folder.root, name)

    /** The same associated data production uses, so a probe here is a probe there. */
    private val ASSOCIATED = "com.wattracker.android.device-credentials-v1".toByteArray(Charsets.UTF_8)

    private fun key(seed: Int): SecretKey = SecretKeySpec(ByteArray(32) { (it + seed).toByte() }, "AES")

    private fun storeOn(
        file: File,
        encryptionKey: SecretKey = key(0),
        associatedData: String = "com.wattracker.android.device-credentials-v1",
        cipher: CredentialCipher? = null,
    ): KeystoreDeviceCredentialStore = KeystoreDeviceCredentialStore(
        file,
        cipher ?: AesGcmCipher(
            keyProvider = { encryptionKey },
            associatedData = associatedData.toByteArray(Charsets.UTF_8),
        ),
    )

    // MARK: - The envelope's layout (the #459 B1 fix)

    /**
     * `doFinal` returns ciphertext and tag, not an IV: the provider draws the
     * IV and `getIV()` is the only place it appears. The earlier cipher returned
     * `doFinal` alone and decrypted without a `GCMParameterSpec`, so every real
     * vault was written with no IV and every later read threw -- a silent unpair
     * per relaunch. This pins the layout the store actually relies on.
     */
    @Test
    fun theEnvelopeIsIvThenCiphertextThenTag() {
        val cipher = AesGcmCipher(
            keyProvider = { key(0) },
            associatedData = "aad".toByteArray(Charsets.UTF_8),
        )
        val plaintext = "the vault body".toByteArray(Charsets.UTF_8)
        val envelope = cipher.encrypt(plaintext)
        assertEquals(
            "the envelope is a 12-byte IV, the body, and a 16-byte tag",
            plaintext.size + 12 + 16,
            envelope.size,
        )

        // The leading 12 bytes really are the IV: a raw cipher that is told
        // about them explicitly opens the rest. That is the same parameter
        // `decrypt` supplies, so this is not a second interpretation.
        val raw = Cipher.getInstance("AES/GCM/NoPadding")
        raw.init(Cipher.DECRYPT_MODE, key(0), GCMParameterSpec(128, envelope.copyOfRange(0, 12)))
        raw.updateAAD("aad".toByteArray(Charsets.UTF_8))
        assertArrayEquals(plaintext, raw.doFinal(envelope, 12, envelope.size - 12))

        assertArrayEquals(plaintext, cipher.decrypt(envelope))
    }

    @Test
    fun theIvIsDrawnFreshForEveryEncrypt() {
        val cipher = AesGcmCipher(
            keyProvider = { key(0) },
            associatedData = "aad".toByteArray(Charsets.UTF_8),
        )
        val plaintext = "same body every time".toByteArray(Charsets.UTF_8)
        val first = cipher.encrypt(plaintext)
        val second = cipher.encrypt(plaintext)
        assertFalse(
            "a repeated (key, IV) is the one fatal GCM failure",
            first.copyOfRange(0, 12).contentEquals(second.copyOfRange(0, 12)),
        )
        assertFalse("and the ciphertext differs too", first.contentEquals(second))
    }

    @Test
    fun anEnvelopeWithNoIvIsRefused() {
        val cipher = AesGcmCipher(
            keyProvider = { key(0) },
            associatedData = "aad".toByteArray(Charsets.UTF_8),
        )
        val envelope = cipher.encrypt("payload".toByteArray(Charsets.UTF_8))
        val bodyOnly = envelope.copyOfRange(12, envelope.size)

        val thrown = try {
            cipher.decrypt(bodyOnly)
            null
        } catch (e: Exception) {
            e
        }
        assertNotNull("an envelope without its IV cannot be opened", thrown)
        assertTrue(
            "and it is refused as a bad file, not reported as a cipher that could not be operated",
            thrown is CredentialCipherException,
        )
    }

    /**
     * A file too short to hold an IV and a tag is evidence about the **file**.
     * Without the cipher's own length check the bytes reach `init`, the provider
     * objects to an IV of the wrong size, and that comes back as "the cipher
     * could not be operated" -- which the store reads as a failed read, so every
     * later save is refused over a file that was simply never an envelope. The
     * #459 follow-up review caught this test asserting only that *some* exception
     * was thrown: SunJCE throws on a short body anyway, so the check could go
     * missing and nothing went red.
     */
    @Test
    fun anEnvelopeTooShortToBeOneIsRefusedAsABadFile() {
        val cipher = AesGcmCipher(
            keyProvider = { key(0) },
            associatedData = "aad".toByteArray(Charsets.UTF_8),
        )

        for (size in listOf(0, 1, 11, 12, 27)) {
            val thrown = try {
                cipher.decrypt(ByteArray(size) { it.toByte() })
                null
            } catch (e: Exception) {
                e
            }
            assertTrue(
                "a $size-byte file is a verdict about the file, not about the cipher",
                thrown is CredentialCipherException,
            )
        }
    }

    // MARK: - Round trip and secrecy

    @Test
    fun theBindingAndTheDesktopTokenRoundTripThroughOneVault() {
        val file = vaultFile()
        val store = storeOn(file)
        store.save(device)
        store.saveLocal(local)
        assertEquals(device, store.load())
        assertEquals(local, store.loadLocal())
        assertEquals("a healthy vault is not an unhealthy store", StoreHealth.Durable, store.health)
        assertFalse("and no member is unreadable", store.cloudMemberUnparsed)
        assertFalse(store.localMemberUnparsed)

        // A second store on the same file is what a relaunch is.
        val relaunched = storeOn(file)
        assertEquals(device, relaunched.load())
        assertEquals(local, relaunched.loadLocal())
        assertFalse(relaunched.cloudMemberUnparsed)
        assertFalse(relaunched.localMemberUnparsed)
    }

    @Test
    fun nothingInTheFileIsInTheClear() {
        val file = vaultFile()
        storeOn(file).apply {
            save(device)
            saveLocal(local)
        }
        val onDisk = file.readBytes().toString(Charsets.ISO_8859_1)
        for (secret in listOf("sub-SECRET-9f3a", "connector-SECRET-4c71", "cred-1", "credential_id", "serverUrl")) {
            assertFalse("the vault leaked \"$secret\" to disk", onDisk.contains(secret))
        }
    }

    @Test
    fun oneFlippedByteRefusesTheVaultAndTheFileStaysPut() {
        val file = vaultFile()
        storeOn(file).save(device)
        val bytes = file.readBytes()
        val middle = bytes.size / 2
        bytes[middle] = (bytes[middle].toInt() xor 0x01).toByte()
        file.writeBytes(bytes)

        val reader = storeOn(file)
        assertNull("a tampered vault is no credential", reader.load())
        assertEquals("and the app learns it was refused, not absent", StoreHealth.UnreadableVault, reader.health)
        assertTrue("the file is not deleted on the way to that answer", file.exists())
    }

    @Test
    fun aVaultWrittenByAnotherKeyIsRefused() {
        val file = vaultFile()
        storeOn(file, encryptionKey = key(1)).save(device)

        val other = storeOn(file, encryptionKey = key(2))
        assertNull(other.load())
        assertEquals(StoreHealth.UnreadableVault, other.health)
    }

    /**
     * The associated data is the vault's own purpose, so an envelope written
     * for a different purpose does not open even under the right key. That is
     * purpose separation, not installation binding: the binding is the
     * per-installation Keystore key, which is why a carried or restored file
     * fails on the device that lacks it.
     */
    @Test
    fun aVaultMeantForAnotherPurposeIsRefusedEvenUnderTheSameKey() {
        val file = vaultFile()
        storeOn(file, associatedData = "com.wattracker.android.device-credentials-v1").save(device)

        val renamedOver = storeOn(file, associatedData = "com.wattracker.android.something-else")
        assertNull(renamedOver.load())
        assertEquals(StoreHealth.UnreadableVault, renamedOver.health)
    }

    // MARK: - The two credentials are independent

    @Test
    fun clearingOneCredentialLeavesTheOtherAlone() {
        val file = vaultFile()
        val store = storeOn(file)
        store.save(device)
        store.saveLocal(local)

        store.clear()
        assertNull(store.load())
        assertEquals(local, store.loadLocal())

        store.clearLocal()
        assertNull(store.loadLocal())
    }

    @Test
    fun aVaultWithNothingInItIsNoFileAtAll() {
        val file = vaultFile()
        val store = storeOn(file)
        store.save(device)
        store.saveLocal(local)
        assertTrue(file.exists())

        store.clear()
        store.clearLocal()
        assertFalse("no empty vault is left lying around", file.exists())
        assertEquals(StoreHealth.Durable, store.health)
        assertNull(store.load())
    }

    @Test
    fun anAbsentFileIsUnpairedAndNotBroken() {
        val store = storeOn(vaultFile("never-written"))
        assertNull(store.load())
        assertNull(store.loadLocal())
        assertEquals("never paired is a different answer from unreadable", StoreHealth.Durable, store.health)
    }

    /**
     * The pairing-over-a-dead-vault case the #304 review made a point of: the
     * store must let the rider get back to work, and it must stop reporting a
     * problem it can no longer see.
     */
    @Test
    fun pairingOverADeadVaultReplacesItEntirely() {
        val file = vaultFile()
        val original = storeOn(file, encryptionKey = key(3))
        original.save(device)

        // The key behind it is gone (restore, Keystore reset): unreadable.
        val orphan = storeOn(file, encryptionKey = key(4))
        assertNull(orphan.load())
        assertEquals(StoreHealth.UnreadableVault, orphan.health)

        val replacement = device.copy(credentialId = "cred-2")
        orphan.save(replacement)
        assertEquals("the report clears once the vault opens again", StoreHealth.Durable, orphan.health)
        assertEquals(replacement, orphan.load())
        // A *fresh* store under the old key cannot open the file: the dead vault
        // was replaced, not merged. (The `original` instance is not used here --
        // it holds its own decoded cache, and production has one store per file.)
        val oldKeyReader = storeOn(file, encryptionKey = key(3))
        assertNull("the dead vault's bytes are gone, not merged in", oldKeyReader.load())
    }

    // MARK: - The #459 M1 fix: a failed read is not an empty vault

    /**
     * The old shape flattened every read failure to an empty vault, and the next
     * `clearLocal()` then deleted the file -- so one transient I/O error during
     * a desktop 401 could take a still-valid cloud pairing with it. A read the
     * filesystem refuses now refuses the mutation instead.
     *
     * The vault file is a directory here because that is the portable way to make
     * `readBytes()` fail. The assertions are about the *mutations*, not the file:
     * a save must not be allowed to overwrite, and a clear must not be allowed to
     * delete, a vault whose contents were never established.
     */
    @Test
    fun aReadTheFilesystemRefusesIsNotAnEmptyVault() {
        val blocked = vaultFile("vault")
        assertTrue(blocked.mkdirs())
        val store = storeOn(blocked)

        assertNull("this attempt answers unpaired", store.load())
        assertEquals(
            "a failed read is not evidence the vault is broken",
            StoreHealth.Unread,
            store.health,
        )

        val clearFailure = try {
            store.clearLocal()
            null
        } catch (e: CredentialStoreException) {
            e
        }
        assertNotNull("a clear on top of a failed read must not act", clearFailure)

        val saveFailure = try {
            store.saveLocal(local)
            null
        } catch (e: CredentialStoreException) {
            e
        }
        assertNotNull("and neither must a save", saveFailure)

        assertTrue("nothing on disk was touched", blocked.isDirectory)
    }

    /**
     * The real case the review asked for (#459 review, finding 5): a vault with a
     * cloud pairing *and* a desktop token on disk, then a read that fails. The
     * cloud pairing must still be there afterwards. The failure is injected
     * through the cipher, which is the portable way to make one read fail while
     * the bytes on disk stay intact -- a directory in place of the file proves
     * the refusal but has no pairing to lose, and on Linux the save half would
     * fail on the rename alone.
     */
    @Test
    fun aFailedReadLeavesTheCloudPairingOnDisk() {
        val file = vaultFile()
        storeOn(file).apply {
            save(device)
            saveLocal(local)
        }

        // Every decrypt now fails as an unavailable cipher: a failed read, not a
        // verdict about the vault. Encrypt still works, so the only thing
        // stopping a rewrite is the store's own refusal.
        val store = KeystoreDeviceCredentialStore(file, DecryptUnavailableCipher())
        assertNull("this attempt answers unpaired", store.load())
        assertEquals("and does not blame the vault", StoreHealth.Unread, store.health)

        val clearFailure = try {
            store.clearLocal()
            null
        } catch (e: CredentialStoreException) {
            e
        }
        assertNotNull("a clear on top of a failed read must not act", clearFailure)

        val saveFailure = try {
            store.saveLocal(local.copy(token = "connector-SECRET-new"))
            null
        } catch (e: CredentialStoreException) {
            e
        }
        assertNotNull("and neither must a save", saveFailure)

        // Read the file back with a store whose key works: the cloud pairing is
        // still on disk, untouched by either refusal.
        val reader = storeOn(file)
        assertEquals("the cloud pairing survived the failed read", device, reader.load())
        assertEquals("and so did the desktop token", local, reader.loadLocal())
    }

    @Test
    fun aReadTheKeyRefusesIsNotAnEmptyVault() {
        val file = vaultFile()
        storeOn(file).save(device)

        val store = KeystoreDeviceCredentialStore(file, KeyDeadCipher())
        assertNull(store.load())

        val clearFailure = try {
            store.clear()
            null
        } catch (e: CredentialStoreException) {
            e
        }
        assertNotNull("a clear on top of a key failure must not act", clearFailure)
        assertTrue("and the vault is left where it is", file.exists())
        assertEquals(StoreHealth.Unavailable, store.health)
    }

    /**
     * A key the real Keystore cannot use surfaces at `init` as
     * `InvalidKeyException` or `ProviderException`, not as the
     * `CredentialKeyException` the old test injected (#459 review, finding 1).
     * This drives the actual JVM cipher with a key of the wrong algorithm, so the
     * production exception really is produced, and asserts it is classified as a
     * key failure rather than as a bad vault.
     */
    @Test
    fun aKeyTheProviderRejectsIsAKeyFailureNotABadVault() {
        val file = vaultFile()
        storeOn(file).save(device)

        // AES-256-GCM under a DES key: `init` throws InvalidKeyException.
        val store = KeystoreDeviceCredentialStore(file, cipherWithWrongAlgorithmKey())
        assertNull("this attempt answers unpaired", store.load())
        assertEquals(
            "a key the provider rejects is not evidence the vault is bad",
            StoreHealth.Unavailable,
            store.health,
        )

        val clearFailure = try {
            store.clear()
            null
        } catch (e: CredentialStoreException) {
            e
        }
        assertNotNull("the removal gate must learn the wipe did not happen", clearFailure)
        assertTrue("and the vault is left where it is", file.exists())
    }

    @Test
    fun aKeyTheProviderRejectsIsARefusedWriteNotABadCode() {
        val store = KeystoreDeviceCredentialStore(vaultFile(), cipherWithWrongAlgorithmKey())

        val thrown = try {
            store.save(device)
            null
        } catch (e: Exception) {
            e
        }
        assertTrue(
            "the pairing screen must get a store failure, not a cipher one",
            thrown is CredentialStoreException,
        )
        assertEquals(
            "so the rider is told the device could not save, not that the code was wrong",
            "Could not save pairing on this device. Restart the app and try again.",
            PairingFailureMessage.text(thrown!!),
        )
    }

    /**
     * The other encrypt-side failure (#459 review, finding 2): a cipher that
     * cannot be operated at all -- the 12-byte IV check is the concrete case on a
     * device whose provider reports its IV differently. It must still reach the
     * caller as a store failure, because `save()` follows a pairing code that has
     * already been spent and a cache that has already been wiped.
     */
    @Test
    fun aCipherThatCannotBeOperatedIsARefusedWriteNotABadCode() {
        val store = KeystoreDeviceCredentialStore(vaultFile(), EncryptUnavailableCipher())

        val thrown = try {
            store.save(device)
            null
        } catch (e: Exception) {
            e
        }
        assertTrue(
            "an unusable cipher must not escape save() as a cipher exception",
            thrown is CredentialStoreException,
        )
        assertEquals(
            "and the rider is told the device could not save, not that the code was wrong",
            "Could not save pairing on this device. Restart the app and try again.",
            PairingFailureMessage.text(thrown!!),
        )
        assertEquals(
            "a cipher that is merely unusable is not evidence the vault is bad",
            StoreHealth.Durable,
            store.health,
        )
    }

    /**
     * An *authenticated* refusal is different: GCM has certified those bytes are
     * not a credential this installation wrote, so a save may replace them (a
     * fresh pairing is the only way back). A clear may not, because deleting on
     * that signal turns "unreadable" into "gone" and recovers nothing.
     */
    @Test
    fun clearingAnUnopenableVaultLeavesItOnDisk() {
        val file = vaultFile()
        storeOn(file, encryptionKey = key(1)).apply {
            save(device)
            saveLocal(local)
        }

        val orphan = storeOn(file, encryptionKey = key(2))
        assertNull(orphan.load())
        assertEquals(StoreHealth.UnreadableVault, orphan.health)

        orphan.clearLocal()
        assertTrue("a clear does not turn \"unreadable\" into \"gone\"", file.exists())

        orphan.save(device.copy(credentialId = "cred-9"))
        assertEquals("a save still replaces it", "cred-9", orphan.load()?.credentialId)
    }

    /**
     * A member this build cannot parse -- one *missing a field this build
     * requires*, not one with an extra field -- is kept as the raw JSON it
     * arrived as. The other member is still served, and a write re-emits the
     * unreadable one unchanged instead of silently dropping it.
     *
     * An extra field from a newer server is a different case and is *not* kept:
     * `fromJson` ignores unknown keys, so such a member parses and the extra field
     * is dropped on the next write. Forward compatibility is per-field, not
     * per-member.
     */
    @Test
    fun aMemberThisBuildCannotParseIsKeptAsRawJson() {
        val file = vaultFile()
        // `paired_device` is missing `subscription_key`, so this build cannot
        // parse it; `local_credentials` is complete.
        val json = """
            {"format":1,
             "paired_device":{"credential_id":"cred-1","signing_namespace":"ns-1"},
             "local_credentials":{"serverUrl":"https://desktop.example:8443",
                                  "token":"connector-SECRET-4c71",
                                  "username":"rider",
                                  "pairedAtMillis":1700000000000}}
        """.trimIndent()
        file.writeBytes(json.toByteArray(Charsets.UTF_8))

        val store = KeystoreDeviceCredentialStore(file, PassthroughCipher())
        assertNull("the member it cannot read is not served", store.load())
        assertEquals("but the other member still is", local, store.loadLocal())
        // Unread, not Durable: the member is on disk but this build cannot parse
        // it, so `load()` answers null without anything having been seen. Durable
        // would read as "looked and found nothing" and one such launch would
        // delete the rider's stored choice for that backend (#484 review, 2).
        assertEquals("an unparsed member leaves that backend unconcluded", StoreHealth.Unread, store.health)
        // The per-member flags: the cloud member is unreadable, the desktop
        // one is served -- one flag per member, not one flag for the vault.
        assertTrue("the unreadable member is flagged", store.cloudMemberUnparsed)
        assertFalse("and the served one is not", store.localMemberUnparsed)

        store.saveLocal(local.copy(token = "connector-SECRET-new"))
        val rewritten = file.readText(Charsets.UTF_8)
        assertTrue(
            "the unreadable member survives the rewrite",
            rewritten.contains("\"signing_namespace\":\"ns-1\""),
        )
        assertTrue("and the written one is the new value", rewritten.contains("connector-SECRET-new"))
        assertTrue("and the cloud member stays unreadable", store.cloudMemberUnparsed)
        assertFalse("and the desktop member reads cleanly", store.localMemberUnparsed)
    }

    // MARK: - Writes

    /**
     * The failure the session's "cache first, credential second" ordering depends
     * on hearing about: a write the filesystem will not take. A vault under a
     * directory that is not there cannot be opened for writing, and the store
     * must report that rather than leave the caller holding a pairing that only
     * exists in memory.
     */
    @Test
    fun aWriteTheFilesystemRefusesIsThrownNotIgnored() {
        val store = storeOn(File(File(folder.root, "no-such-directory"), "vault"))

        val thrown = try {
            store.save(device)
            null
        } catch (e: CredentialStoreException) {
            e
        }
        assertNotNull("a refused credential write must be reported", thrown)
        assertFalse(
            "and no half-written envelope is left behind",
            File(folder.root, "no-such-directory").exists(),
        )
    }

    /**
     * The other half of "reported, not ignored": the vault's *replacement* cannot
     * land. The temp file writes fine and the rename onto a non-empty directory
     * cannot -- on either platform this suite runs on -- and the caller must hear
     * about it rather than go on holding a pairing that exists only in this
     * process.
     */
    @Test
    fun aVaultThatCannotBeReplacedIsReportedAndLeavesNoEnvelopeBehind() {
        val blocked = vaultFile("vault")
        assertTrue(blocked.mkdirs())
        File(blocked, "in-the-way").writeText("x")
        val store = storeOn(blocked)

        val thrown = try {
            store.saveLocal(local)
            null
        } catch (e: CredentialStoreException) {
            e
        }
        assertNotNull("a rename the filesystem refuses must be reported", thrown)
        assertFalse(
            "and no envelope is left beside the vault for the next launch to find",
            File(folder.root, "vault.tmp").exists(),
        )
    }

    // MARK: - Format and envelope opacity

    /**
     * A format this build does not describe is unreadable, not guessed at. The
     * passthrough cipher lets the test write the body directly, since the real
     * store's version constant is its own business.
     */
    @Test
    fun anUnknownFormatIsRefusedRatherThanGuessedAt() {
        val file = vaultFile()
        file.writeBytes("""{"format":2,"paired_device":{"credential_id":"x"}}""".toByteArray(Charsets.UTF_8))
        val store = KeystoreDeviceCredentialStore(file, PassthroughCipher())
        assertNull(store.load())
        assertEquals(StoreHealth.UnreadableVault, store.health)
    }

    @Test
    fun anEmptyWellFormedVaultIsUnpairedAndNotBroken() {
        val file = vaultFile()
        file.writeBytes("""{"format":1}""".toByteArray(Charsets.UTF_8))
        val store = KeystoreDeviceCredentialStore(file, PassthroughCipher())
        assertNull(store.load())
        assertEquals("a vault that reads and holds nothing is not a broken store", StoreHealth.Durable, store.health)
    }

    /**
     * The store treats the envelope as opaque bytes: it never looks inside for an
     * IV, a length or a magic prefix. The IV's position is the cipher's contract,
     * not the store's.
     */
    @Test
    fun theStoreNeverLooksInsideTheEnvelope() {
        val file = vaultFile()
        val store = KeystoreDeviceCredentialStore(file, OpaqueEnvelopeCipher())
        store.save(device)
        store.saveLocal(local)
        assertEquals(device, store.load())
        assertEquals(local, store.loadLocal())
    }

    // MARK: - The key and the read cache

    @Test
    fun theInMemoryFallbackSaysSoAboutItself() {
        // #195's pairing screen asks the store what it promises about the next
        // launch; the in-memory one must not be allowed to answer "durable".
        assertEquals(StoreHealth.Unavailable, InMemoryDeviceCredentialStore().health)
    }

    /**
     * The key is taken while the store is being built, and once. Both halves
     * matter: a Keystore that will not hand over a key has to fail where its
     * caller can still choose a fallback, not on the write that follows a spent
     * pairing code; and the alias is fixed for the life of the process, so a
     * Keystore round trip per `loadLocal()` is waste.
     */
    @Test
    fun theKeyIsTakenBeforeTheStoreExistsAndOnlyOnceAfterThat() {
        var reads = 0
        val provider = eagerKeyProvider {
            reads++
            key(7)
        }
        assertEquals("the load ran during construction, not on first use", 1, reads)
        repeat(4) { provider() }
        assertEquals("and one read covers every later operation", 1, reads)
    }

    @Test
    fun aKeystoreThatWantsNoPartFailsAtConstructionWhereTheCallerCanHearIt() {
        val thrown = try {
            eagerKeyProvider { throw CredentialKeyStore.CredentialKeyException("the Android Keystore is unavailable") }
            null
        } catch (e: CredentialKeyStore.CredentialKeyException) {
            e
        }
        assertNotNull("the store must not be built around a key that does not exist", thrown)
    }

    /**
     * `loadLocal()` is the desktop connector's per-request path, so the decoded
     * vault is cached under the store's lock and replaced by every successful
     * write (#459 review, L1). One launch reads the file once.
     */
    @Test
    fun aLaunchReadsTheVaultOnceNoMatterHowManyReads() {
        val file = vaultFile()
        // A real vault on disk first, written by a store the counter does not
        // see: the launch under test starts with something to read.
        storeOn(file).apply {
            save(device)
            saveLocal(local)
        }

        val counting = CountingCipher(AesGcmCipher(
            keyProvider = { key(0) },
            associatedData = "com.wattracker.android.device-credentials-v1".toByteArray(Charsets.UTF_8),
        ))
        val store = storeOn(file, cipher = counting)

        repeat(5) {
            assertEquals(device, store.load())
            assertEquals(local, store.loadLocal())
        }
        assertEquals("ten reads opened the file once", 1, counting.decrypts)

        store.save(device.copy(credentialId = "cred-2"))
        assertEquals("and a write on top of a cached vault does not re-read it", 1, counting.decrypts)
        assertEquals("while still wrapping exactly once", 1, counting.encrypts)
        assertEquals("cred-2", store.load()?.credentialId)
    }

    @Test
    fun theCacheSeesEveryWrite() {
        val store = storeOn(vaultFile())
        assertEquals(null, store.load())
        store.save(device)
        assertEquals(device, store.load())
        store.save(device.copy(credentialId = "cred-2"))
        assertEquals("cred-2", store.load()?.credentialId)
        store.clear()
        assertNull(store.load())
    }

    // MARK: - Failure typing

    /**
     * "No key" and "bad vault" are different advice: one means pair again and
     * the file is replaced, the other means this device cannot save a pairing at
     * all. If the cipher wraps a key failure into a cipher failure -- or the
     * store catches both alike -- the two collapse and the screen lies.
     */
    @Test
    fun aKeyFailureStaysAKeyFailureThroughTheCipher() {
        val cipher = AesGcmCipher(
            keyProvider = { throw CredentialKeyStore.CredentialKeyException("the credential key could not be read") },
            associatedData = "aad".toByteArray(Charsets.UTF_8),
        )

        val readFailure = try {
            cipher.decrypt(ByteArray(64))
            null
        } catch (e: Exception) {
            e
        }
        assertTrue(
            "a read must be able to say the key is gone, not that the vault is wrong",
            readFailure is CredentialKeyStore.CredentialKeyException,
        )

        val writeFailure = try {
            cipher.encrypt("x".toByteArray(Charsets.UTF_8))
            null
        } catch (e: Exception) {
            e
        }
        assertTrue(
            "and so must a write",
            writeFailure is CredentialKeyStore.CredentialKeyException,
        )
    }

    @Test
    fun aKeyThatCannotBeUsedSaysUnavailableRatherThanBlamingTheVault() {
        val file = vaultFile()
        storeOn(file).save(device)   // a real vault, written while the key still worked

        val orphan = KeystoreDeviceCredentialStore(file, KeyDeadCipher())
        assertNull(orphan.load())
        assertEquals(
            """"pair again replaces it" is wrong advice when nothing can be written""",
            StoreHealth.Unavailable,
            orphan.health,
        )
        assertTrue("and the vault is left where it is", file.exists())
    }

    @Test
    fun aWriteTheKeyRefusesIsARefusedWriteAndSaysSoAfterwards() {
        val store = KeystoreDeviceCredentialStore(vaultFile(), KeyDeadCipher())

        val thrown = try {
            store.save(device)
            null
        } catch (e: CredentialStoreException) {
            e
        }
        assertNotNull("the session has to learn the pairing did not persist", thrown)
        assertEquals(StoreHealth.Unavailable, store.health)
    }

    // MARK: - The failure taxonomy, at the point where it is decided

    /**
     * A JVM test cannot make a real Keystore provider fail on purpose, so the
     * mapping is pinned where the mapping lives. Both halves matter: an unusable
     * key is a key failure (the store must not blame the vault, and must refuse
     * the mutation), and a provider that merely failed to answer is a failed
     * operation, which must not stick to the rest of the launch (#459 follow-up
     * review, availability finding -- a brief keystore-daemon error used to be
     * recorded as a dead key for the whole process).
     */
    @Test
    fun aProviderThatFailedToAnswerIsAFailedOperationNotADeadKey() {
        assertTrue(
            "init: the daemon, not the key",
            classifyInitFailure(ProviderException("keystore daemon shrugged"))
                is CredentialCipherUnavailableException,
        )
        assertTrue(
            "and the same at doFinal",
            classifyOperationFailure("could not encrypt the credential vault", ProviderException("shrugged"))
                is CredentialCipherUnavailableException,
        )
    }

    @Test
    fun aKeyThatCannotBeUsedIsAKeyFailureAtEitherStage() {
        assertTrue(
            classifyInitFailure(InvalidKeyException("the key is not usable"))
                is CredentialKeyStore.CredentialKeyException,
        )
        assertTrue(
            classifyInitFailure(UnrecoverableKeyException("the entry is corrupt"))
                is CredentialKeyStore.CredentialKeyException,
        )
        assertTrue(
            classifyOperationFailure("could not encrypt the credential vault", InvalidKeyException("the key is not usable"))
                is CredentialKeyStore.CredentialKeyException,
        )
    }

    @Test
    fun anythingElseAtTheProviderIsAFailedOperation() {
        for (failure in listOf(IllegalStateException("cipher is in the wrong state"), NullPointerException())) {
            assertTrue(
                "init: $failure",
                classifyInitFailure(failure) is CredentialCipherUnavailableException,
            )
            assertTrue(
                "doFinal: $failure",
                classifyOperationFailure("could not operate", failure) is CredentialCipherUnavailableException,
            )
        }
        // A failure already named by the Keystore keeps its own name.
        val named = CredentialKeyStore.CredentialKeyException("the credential key could not be read")
        assertTrue(classifyInitFailure(named) === named)
        assertTrue(classifyOperationFailure("could not operate", named) === named)
    }

    // MARK: - Provisioning the key before a store exists (the availability fix)

    /**
     * The stuck device the review described: a Keystore entry that exists, is
     * readable and is non-exportable, and cannot be *used*. Reading the handle as
     * proof of a working key left the app reporting unpaired on every launch and
     * refusing every save after a pairing code had been spent, with nothing
     * shorter of clearing app data to fix it. Provisioning drives the key once,
     * through the real cipher, before a store exists.
     */
    @Test
    fun aHealthyKeyIsTakenOnceAndNeverRecreated() {
        val file = vaultFile()
        var loads = 0
        var recreations = 0

        val cipher = provisionCipher(
            vaultFile = file,
            loadKey = { loads++; key(0) },
            recreateKey = { recreations++; key(1) },
            associatedData = ASSOCIATED,
        )

        assertEquals("one Keystore round trip for the whole launch", 1, loads)
        assertEquals("a working key is not replaced", 0, recreations)
        assertArrayEquals(
            "and the cipher it hands over is the production one",
            "body".toByteArray(Charsets.UTF_8),
            cipher.decrypt(cipher.encrypt("body".toByteArray(Charsets.UTF_8))),
        )
        assertFalse("the probe wrote nothing anywhere", file.exists())
        assertEquals(
            "the probe wrote nothing anywhere, not even a temp file",
            0,
            folder.root.listFiles()?.size ?: 0,
        )
    }

    /**
     * A dead key over *no vault* is a lockout rather than a lock: nothing would
     * be lost by a fresh key, and the alternative is a device that can never
     * pair. The DES key is the honest failure -- `init` rejects it for
     * AES/GCM with the real `InvalidKeyException`.
     */
    @Test
    fun aDeadKeyWithNoVaultOnDiskIsReplacedOnce() {
        val file = vaultFile()
        var loads = 0
        var recreations = 0

        val cipher = provisionCipher(
            vaultFile = file,
            loadKey = { loads++; SecretKeySpec(ByteArray(8) { 1 }, "DES") },
            recreateKey = { recreations++; key(5) },
            associatedData = ASSOCIATED,
        )

        assertEquals("the dead key was probed, not trusted", 1, loads)
        assertEquals("and replaced exactly once", 1, recreations)
        assertArrayEquals(
            "the recovered store wraps and unwraps",
            "body".toByteArray(Charsets.UTF_8),
            cipher.decrypt(cipher.encrypt("body".toByteArray(Charsets.UTF_8))),
        )
        assertFalse("and recovery wrote no vault of its own", file.exists())
    }

    /**
     * A dead key over a vault that is *there* is a different device: that file
     * may open again under a key that works next launch, and a new key would
     * make a vault this launch never read permanently unreadable. So the alias
     * stays, the bytes stay, and the caller falls back to memory and says so.
     */
    @Test
    fun aDeadKeyWithAVaultOnDiskNeverReplacesTheKey() {
        val file = vaultFile()
        storeOn(file).apply {
            save(device)
            saveLocal(local)
        }
        val bytesBefore = file.readBytes()
        var recreations = 0

        val thrown = try {
            provisionCipher(
                vaultFile = file,
                loadKey = { SecretKeySpec(ByteArray(8) { 1 }, "DES") },
                recreateKey = { recreations++; key(5) },
                associatedData = ASSOCIATED,
            )
            null
        } catch (e: CredentialKeyStore.CredentialKeyException) {
            e
        }
        assertNotNull("a key that cannot be operated has to fail before a store exists", thrown)
        assertEquals("and no vault may pay for it", 0, recreations)
        assertArrayEquals("the vault is byte for byte what it was", bytesBefore, file.readBytes())

        val reader = storeOn(file)
        assertEquals("and it still opens under its own key", device, reader.load())
        assertEquals("both halves of it", local, reader.loadLocal())
    }

    @Test
    fun aReplacementKeyThatAlsoCannotBeOperatedStillFailsAtProvisioning() {
        val file = vaultFile()
        var recreations = 0

        val thrown = try {
            provisionCipher(
                vaultFile = file,
                loadKey = { SecretKeySpec(ByteArray(8) { 1 }, "DES") },
                recreateKey = { recreations++; SecretKeySpec(ByteArray(8) { 2 }, "DES") },
                associatedData = ASSOCIATED,
            )
            null
        } catch (e: CredentialKeyStore.CredentialKeyException) {
            e
        }
        assertNotNull("two unusable keys are not a usable store", thrown)
        assertEquals("and the alias was replaced exactly once, not retried forever", 1, recreations)
        assertFalse("and nothing was written while trying", file.exists())
    }

    @Test
    fun aKeystoreThatWillNotRecreateAKeyIsAKeyFailureToo() {
        val thrown = try {
            provisionCipher(
                vaultFile = vaultFile(),
                loadKey = { SecretKeySpec(ByteArray(8) { 1 }, "DES") },
                recreateKey = { throw CredentialKeyStore.CredentialKeyException("the Keystore will not delete the entry") },
                associatedData = ASSOCIATED,
            )
            null
        } catch (e: CredentialKeyStore.CredentialKeyException) {
            e
        }
        assertNotNull(
            "the caller's fallback is chosen on a key exception, so that is what has to arrive",
            thrown,
        )
    }

    /** A cipher whose key is gone: no key to ask, rather than a bad envelope. */
    private class KeyDeadCipher : CredentialCipher {
        override fun encrypt(plaintext: ByteArray): ByteArray =
            throw CredentialKeyStore.CredentialKeyException("the Android Keystore is unavailable")

        override fun decrypt(envelope: ByteArray): ByteArray =
            throw CredentialKeyStore.CredentialKeyException("the credential key could not be read")
    }

    /**
     * A cipher that cannot decrypt but can encrypt: the failed-read case with the
     * bytes on disk intact, so a save that was wrongly allowed would visibly
     * rewrite the vault.
     */
    private class DecryptUnavailableCipher : CredentialCipher {
        private val inner = AesGcmCipher(
            keyProvider = { SecretKeySpec(ByteArray(32) { 0 }, "AES") },
            associatedData = "com.wattracker.android.device-credentials-v1".toByteArray(Charsets.UTF_8),
        )

        override fun encrypt(plaintext: ByteArray): ByteArray = inner.encrypt(plaintext)

        override fun decrypt(envelope: ByteArray): ByteArray =
            throw CredentialCipherUnavailableException("the credential cipher is unavailable")
    }

    /**
     * The real JVM cipher under a key of the wrong algorithm, so `init` throws the
     * `InvalidKeyException` a Keystore key failure actually produces.
     */
    private fun cipherWithWrongAlgorithmKey(): CredentialCipher = AesGcmCipher(
        keyProvider = { SecretKeySpec(ByteArray(8) { 1 }, "DES") },
        associatedData = "com.wattracker.android.device-credentials-v1".toByteArray(Charsets.UTF_8),
    )

    /** A cipher that cannot encrypt: the unusable-provider case. */
    private class EncryptUnavailableCipher : CredentialCipher {
        override fun encrypt(plaintext: ByteArray): ByteArray =
            throw CredentialCipherUnavailableException("the cipher did not produce a 12-byte IV")

        override fun decrypt(envelope: ByteArray): ByteArray =
            throw CredentialCipherUnavailableException("the credential cipher is unavailable")
    }

    /** A cipher that adds nothing, so the test can address the store's own rules. */
    private class PassthroughCipher : CredentialCipher {
        override fun encrypt(plaintext: ByteArray): ByteArray = plaintext
        override fun decrypt(envelope: ByteArray): ByteArray = envelope
    }

    /** A cipher whose envelope has no structure at all: no IV prefix, no version. */
    private class OpaqueEnvelopeCipher : CredentialCipher {
        override fun encrypt(plaintext: ByteArray): ByteArray = PREFIX + plaintext.reversedArray()
        override fun decrypt(envelope: ByteArray): ByteArray =
            envelope.copyOfRange(PREFIX.size, envelope.size).reversedArray()

        private companion object {
            val PREFIX = byteArrayOf(7, 0, 0, 42, -1)
        }
    }

    /** Counts how often the store actually went to the cipher. */
    private class CountingCipher(private val inner: CredentialCipher) : CredentialCipher {
        var encrypts = 0
        var decrypts = 0

        override fun encrypt(plaintext: ByteArray): ByteArray {
            encrypts++
            return inner.encrypt(plaintext)
        }

        override fun decrypt(envelope: ByteArray): ByteArray {
            decrypts++
            return inner.decrypt(envelope)
        }
    }

    /** Fails the first decrypt transiently, then delegates to [inner]. */
    private class FailFirstDecryptCipher(private val inner: CredentialCipher) : CredentialCipher {
        private var failedOnce = false

        override fun encrypt(plaintext: ByteArray): ByteArray = inner.encrypt(plaintext)

        override fun decrypt(envelope: ByteArray): ByteArray {
            if (!failedOnce) {
                failedOnce = true
                throw CredentialCipherUnavailableException("transient provider hiccup")
            }
            return inner.decrypt(envelope)
        }
    }

    @Test
    fun aFirstVaultReadFailureFollowedByASucceedingLocalReadKeepsACloudOverride() {
        // Finding N2 against the real credential store: the vault holds both
        // pairings. The first read (CloudSession's constructor) hits a
        // transient cipher failure -> returns null, health becomes Unread,
        // cache stays unset. The second read (local.isPaired) succeeds ->
        // health clears back to Durable. Snapshotting cloud health before the
        // local read keeps a stored Cloud override instead of deleting it.
        val file = vaultFile("n2-transient")
        val realCipher = AesGcmCipher(keyProvider = { key(0) }, associatedData = ASSOCIATED)
        val writer = storeOn(file, cipher = realCipher)
        writer.save(device)
        writer.saveLocal(local)

        val store = storeOn(file, cipher = FailFirstDecryptCipher(realCipher))
        // Simulate CloudSession's constructor read failing transiently.
        val cloudPairedAtInit = store.load() != null
        assertFalse(cloudPairedAtInit)
        assertEquals(StoreHealth.Unread, store.health)

        val observations = launchObservations(
            cloudSessionBuilt = true,
            cloudPaired = { cloudPairedAtInit },
            cloudVaultHealth = { store.health },
            localPaired = { store.loadLocal() != null },
            localVaultHealth = { store.health },
            cloudMemberUnparsed = { store.cloudMemberUnparsed },
            localMemberUnparsed = { store.localMemberUnparsed },
        )

        // The second read succeeded and cleared the store's health to Durable,
        // yet the cloud observation stays Unknown and keeps the Cloud override.
        assertEquals(StoreHealth.Durable, store.health)
        assertEquals(BackendObservation.Unknown, observations.cloud)
        assertEquals(BackendObservation.Paired, observations.local)

        val startup = decideStartupSelection(
            storedName = "Cloud",
            stored = BackendSelection.Cloud,
            cloud = observations.cloud,
            local = observations.local,
        )
        assertEquals(BackendSelection.Cloud, startup.selection)
        assertFalse(startup.deleteStoredPreference)
    }
}
