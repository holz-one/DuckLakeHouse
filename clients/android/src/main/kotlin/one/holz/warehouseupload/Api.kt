package one.holz.warehouseupload

import org.json.JSONException
import org.json.JSONObject
import java.io.IOException
import java.io.OutputStream
import java.net.HttpURLConnection
import java.net.Inet6Address
import java.net.InetAddress
import java.net.URI
import java.net.URL

/** A problem with a message for the user. [status] is the HTTP status, or null without an answer. */
class Failed(message: String, val status: Int? = null) : Exception(message) {
    /** Whether it may work a little later. 409: the upload stands elsewhere, so it is asked again. */
    val passing get() = status == null || status in setOf(408, 409, 429, 500, 502, 503, 504)
}

/** Requests to a DuckLakeHouse server, as warehouse_upload.py makes them. */
class Api(val server: String, private val key: String?) {

    fun get(path: String) = request(server + path, "GET", auth = true)

    fun post(path: String, body: JSONObject): JSONObject {
        val bytes = body.toString().toByteArray()
        return request(server + path, "POST", "application/json", bytes.size.toLong(), auth = true, readTimeout = 600_000) { it.write(bytes) }
    }

    /** Sends a part to a signed address. Android can't send PATCH, so it is POST, which the server takes as well. */
    fun part(url: String, offset: Long, data: ByteArray, length: Int): Long =
        request(url, "POST", "application/octet-stream", length.toLong(), auth = false, readTimeout = 120_000,
            headers = mapOf("Upload-Offset" to offset.toString())) { it.write(data, 0, length) }.getLong("offset")

    fun resolve(address: String): String = URI(server + "/").resolve(address).toString()

    private fun request(
        url: String, method: String, contentType: String? = null, length: Long = 0, auth: Boolean,
        readTimeout: Int = 60_000, headers: Map<String, String> = emptyMap(), write: ((OutputStream) -> Unit)? = null,
    ): JSONObject {
        val c = URL(url).openConnection() as HttpURLConnection
        try {
            c.instanceFollowRedirects = false  // the key must only go to the address that was entered
            c.connectTimeout = 15_000
            c.readTimeout = readTimeout
            c.requestMethod = method
            c.setRequestProperty("Accept", "application/json")
            if (auth && !key.isNullOrEmpty()) c.setRequestProperty("Authorization", "Bearer $key")
            headers.forEach { (k, v) -> c.setRequestProperty(k, v) }
            if (write != null) {
                c.doOutput = true
                c.setFixedLengthStreamingMode(length)
                contentType?.let { c.setRequestProperty("Content-Type", it) }
                c.outputStream.use(write)
            }
            val status = c.responseCode
            val text = (if (status >= 400) c.errorStream else c.inputStream)?.use { it.readBytes().decodeToString() } ?: ""
            val answer = try {
                JSONObject(text)
            } catch (_: JSONException) {
                throw Failed("The server's answer was not understood (HTTP $status)", status)
            }
            if (status >= 300 || answer.optString("status") == "error") {
                throw Failed(answer.optString("error").ifEmpty { "HTTP $status" }, status)
            }
            return answer
        } catch (e: IOException) {
            throw Failed("The server can't be reached: ${e.message ?: e.javaClass.simpleName}")
        } finally {
            c.disconnect()
        }
    }

    companion object {
        /** The address as it is kept. http only in the own network: anyone on the way could read the key. Not on the main thread. */
        fun checkServer(entered: String): String {
            var address = entered.trim()
            if ("://" !in address) address = "https://$address"
            address = address.substringBefore("://") + "://" + address.substringAfter("://").trimEnd('/')
            val uri = try { URI(address) } catch (_: Exception) { null }
            if (uri == null || uri.scheme !in setOf("http", "https") || uri.host.isNullOrEmpty() ||
                !uri.rawPath.isNullOrEmpty() || uri.rawQuery != null || uri.rawFragment != null || uri.rawUserInfo != null) {
                throw Failed("Enter an address such as https://ducklake.lab.example.com or http://10.0.2.1:5000")
            }
            if (uri.scheme == "http") {
                val found = try { InetAddress.getAllByName(uri.host).toList() } catch (_: IOException) {
                    throw Failed("No address was found for ${uri.host}")
                }
                if (!found.all(::isPrivate)) throw Failed("Use https:// for a server outside your own network")
            }
            return address
        }

        private fun isPrivate(a: InetAddress) = a.isSiteLocalAddress || a.isLoopbackAddress || a.isLinkLocalAddress ||
            (a is Inet6Address && (a.address[0].toInt() and 0xfe) == 0xfc)  // fc00::/7
    }
}
