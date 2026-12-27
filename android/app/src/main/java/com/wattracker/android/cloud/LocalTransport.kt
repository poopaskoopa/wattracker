package com.wattracker.android.cloud

import java.io.ByteArrayOutputStream
import java.io.IOException
import java.io.InputStream
import java.net.HttpURLConnection
import java.net.SocketTimeoutException
import java.net.URL
import kotlinx.coroutines.CancellationException
import kotlinx.coroutines.Dispatchers
import kotlinx.coroutines.withContext

internal fun sanitizeUrl(url: String): String {
    return url.replace(Regex("(?i)([?&]token=)[^&]*"), "$1<redacted>")
}

/**
 * Thrown when a local desktop response body exceeds the configured byte cap,
 * instead of silently returning a truncated payload.
 */
class LocalResponseTooLargeException(
    val limitBytes: Int,
    val serverPaged: Boolean = false,
) : IOException("Local response exceeded $limitBytes byte limit")

/**
 * Reads a response stream up to [cap] bytes and checks one extra byte past the
 * cap so an exact-cap body succeeds while any larger body fails explicitly with
 * [LocalResponseTooLargeException] instead of returning partial JSON.
 */
internal fun readBounded(
    stream: InputStream,
    cap: Int = MAX_RESPONSE_BYTES,
    deadline: Long = Long.MAX_VALUE,
    now: () -> Long = { System.currentTimeMillis() },
    serverPaged: Boolean = false,
): ByteArray {
    require(cap >= 0) { "cap must be non-negative" }
    val out = ByteArrayOutputStream()
    val chunk = ByteArray(8192)
    while (out.size() < cap) {
        val read = stream.read(chunk, 0, minOf(chunk.size, cap - out.size()))
        if (read == -1) return out.toByteArray()
        out.write(chunk, 0, read)
        if (now() > deadline) throw SocketTimeoutException("the response exceeded the overall deadline")
    }
    val extra = stream.read()
    if (now() > deadline) throw SocketTimeoutException("the response exceeded the overall deadline")
    if (extra != -1) throw LocalResponseTooLargeException(cap, serverPaged = serverPaged)
    return out.toByteArray()
}

data class LocalRequest(
    val method: String,
    val url: String,
    val headers: Map<String, String> = emptyMap(),
    val body: ByteArray = ByteArray(0),
) {
    override fun toString(): String =
        "LocalRequest(method=$method, url=${sanitizeUrl(url)}, headers={${headerSummary()}}, body=${body.size}B)"

    private fun headerSummary(): String =
        headers.entries.joinToString(", ") { (name, value) ->
            val isSensitive = name.equals("Authorization", ignoreCase = true) ||
                name.equals("Cookie", ignoreCase = true)
            "$name=${if (isSensitive) "<redacted>" else value}"
        }
}

data class LocalResponse(
    val status: Int,
    val body: ByteArray,
    val url: String,
    val headers: Map<String, List<String>> = emptyMap(),
) {
    val location: String?
        get() = header("Location")

    val setCookies: List<String>
        get() = headers.entries
            .filter { it.key.equals("Set-Cookie", ignoreCase = true) }
            .flatMap { it.value }

    val setCookie: String?
        get() = setCookies.firstOrNull()

    val retryAfterSeconds: Double?
        get() = header("Retry-After")?.toDoubleOrNull()

    private fun header(name: String): String? {
        return headers.entries.firstOrNull { it.key.equals(name, ignoreCase = true) }?.value?.firstOrNull()
    }

    override fun toString(): String =
        "LocalResponse(status=$status, body=${body.size}B, url=${sanitizeUrl(url)}, headers={${headerSummary()}})"

    private fun headerSummary(): String =
        headers.entries.joinToString(", ") { (name, values) ->
            val isSensitive = name.equals("Set-Cookie", ignoreCase = true) ||
                name.equals("Cookie", ignoreCase = true) ||
                name.equals("Authorization", ignoreCase = true)
            val valStr = if (isSensitive) "[<redacted>]" else values.toString()
            "$name=$valStr"
        }
}

interface LocalTransport {
    suspend fun send(request: LocalRequest): LocalResponse
}

class HttpLocalTransport(
    private val connectTimeoutMs: Int = 10_000,
    private val readTimeoutMs: Int = 20_000,
    private val requestDeadlineMs: Long = 40_000L,
    private val maxResponseBytes: Int = MAX_RESPONSE_BYTES,
    private val clock: () -> Long = { System.currentTimeMillis() },
) : LocalTransport {

    override suspend fun send(request: LocalRequest): LocalResponse = withContext(Dispatchers.IO) {
        val deadline = clock() + requestDeadlineMs
        val conn = try {
            (URL(request.url).openConnection() as HttpURLConnection).apply {
                requestMethod = request.method
                connectTimeout = connectTimeoutMs
                readTimeout = readTimeoutMs
                instanceFollowRedirects = false
                useCaches = false
                request.headers.forEach { (key, value) -> setRequestProperty(key, value) }
            }
        } catch (e: CancellationException) {
            throw e
        } catch (e: IOException) {
            throw e
        } catch (e: Exception) {
            throw IOException("Local transport error", e)
        }

        try {
            if (request.body.isNotEmpty()) {
                conn.doOutput = true
                conn.outputStream.use { it.write(request.body) }
            }

            val status = conn.responseCode
            if (clock() > deadline) throw SocketTimeoutException("the request exceeded the overall deadline")
            val responseHeaders = conn.headerFields.filterKeys { it != null }
            val serverPaged = responseHeaders.entries.any { (k, v) ->
                k.equals("X-Activities-Paged", ignoreCase = true) && v.any { it.trim() == "1" }
            }
            val stream = if (status in 200..399) conn.inputStream else conn.errorStream
            val body = stream?.use { input ->
                readBounded(
                    stream = input,
                    cap = maxResponseBytes,
                    deadline = deadline,
                    now = clock,
                    serverPaged = serverPaged,
                )
            } ?: ByteArray(0)

            val finalUrl = conn.url.toString()

            LocalResponse(
                status = status,
                body = body,
                url = finalUrl,
                headers = responseHeaders,
            )
        } catch (e: CancellationException) {
            throw e
        } catch (e: IOException) {
            throw e
        } catch (e: Exception) {
            throw IOException("Local transport error", e)
        } finally {
            conn.disconnect()
        }
    }
}
