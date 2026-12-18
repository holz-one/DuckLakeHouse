package one.holz.warehouseupload

import android.content.Context
import android.os.SystemClock
import org.json.JSONObject
import java.io.FileNotFoundException
import java.io.InputStream
import java.security.MessageDigest

/** Stops the work when the job has to end. Uploads go on from there the next time. */
class Stopped : Exception()

/** For the whole queue: the key or the space is missing, so the other files would fail too. */
class StopAll(message: String) : Exception(message)

/**
 * Uploads one file in parts, as warehouse_upload.py does: the server says how much has arrived, so an upload goes on
 * where it stopped, and files that are there already are skipped.
 */
class Uploader(private val context: Context, private val api: Api, private val stopped: () -> Boolean) {

    /** Progress of the file being uploaded, for the screen and the notification. */
    @Volatile var sent = 0L
    @Volatile var size = 0L
    private val buffer = ByteArray(MAX_PART)

    /** The path on the server, and whether it was there already. */
    fun upload(entry: Entry): Pair<String, Boolean> {
        var lastProgress = SystemClock.elapsedRealtime()
        var wait = 1000L
        var best = -1L

        fun again(e: Failed) {
            if (!e.passing) throw e
            if (SystemClock.elapsedRealtime() - lastProgress > GIVE_UP_AFTER) throw Retry(e.message ?: "")
            sleep(wait)
            wait = (wait * 2).coerceAtMost(30_000)
        }

        while (true) {
            if (stopped()) throw Stopped()
            val file = describe(entry)
            val job = try {
                api.post("/warehouse/uploads", JSONObject().apply {
                    put("path", entry.target); put("size", file.size); put("if_exists", "rename")
                    file.modified?.let { put("modified", if (it % 1.0 == 0.0) it.toLong() else it) }
                })
            } catch (e: Failed) {
                stopAllFor(e)
                again(e)
                continue
            }
            if (job.getString("state") == "exists") return job.getString("path") to true
            val url = api.resolve(job.getString("url"))
            var offset = job.getLong("offset")
            size = job.getLong("size")
            sent = offset
            val part = job.optInt("part_size", MAX_PART).coerceIn(64 * 1024, MAX_PART)
            // The checksum can only be made of a file that is sent from the start in one go
            val digest = if (offset == 0L) MessageDigest.getInstance("SHA-256") else null
            try {
                open(entry).use { input ->
                    skipTo(input, offset)
                    while (offset < size) {
                        if (stopped()) throw Stopped()
                        val n = readFully(input, (size - offset).coerceAtMost(part.toLong()).toInt())
                        if (n == 0) throw Failed("The file became shorter during the upload", 400)
                        val now = api.part(url, offset, buffer, n)
                        if (now != offset + n) throw Failed("The upload goes on from another place", 409)
                        digest?.update(buffer, 0, n)
                        offset = now
                        sent = offset
                        if (offset > best) {
                            best = offset; lastProgress = SystemClock.elapsedRealtime(); wait = 1000
                        }
                    }
                }
                if (describe(entry) != file) throw Failed("The file changed during the upload", 400)
                val body = JSONObject().put("store", job.getString("store"))
                digest?.let { d -> body.put("sha256", d.digest().joinToString("") { "%02x".format(it) }) }
                return api.post("/warehouse/uploads/${job.getString("id")}/finish", body).getString("path") to false
            } catch (e: Failed) {
                stopAllFor(e)
                // An address that has run out, an answer that got lost or a part in another place: asking again tells
                if (e.status in setOf(403, 404, 409)) {
                    if (SystemClock.elapsedRealtime() - lastProgress > GIVE_UP_AFTER) throw Retry(e.message ?: "")
                    sleep(1000)
                } else {
                    again(e)
                }
            }
        }
    }

    private fun describe(entry: Entry) = try {
        Files.describe(context, entry.uri)
    } catch (e: SecurityException) {
        throw Failed(if (entry.auto) "This app may not read it any more" else "The app may not read it any more. Share it again.", 400)
    } catch (e: FileNotFoundException) {
        throw Failed("It is no longer on the phone", 400)
    } catch (e: IllegalArgumentException) {
        throw Failed("It is no longer on the phone", 400)
    }

    private fun open(entry: Entry) = try {
        Files.open(context, entry.uri)
    } catch (e: SecurityException) {
        throw Failed("The app may not read it any more. Share it again.", 400)
    } catch (e: FileNotFoundException) {
        throw Failed("It is no longer on the phone", 400)
    }

    private fun stopAllFor(e: Failed) {
        when (e.status) {
            401 -> throw StopAll("The server doesn't accept the API key any more. Connect again with a new key.")
            507 -> throw StopAll(e.message ?: "The Warehouse is full")
        }
    }

    private fun skipTo(input: InputStream, offset: Long) {
        var left = offset
        while (left > 0) {
            val n = input.skip(left)
            if (n <= 0) {
                if (input.read() < 0) throw Failed("The file became shorter during the upload", 400)
                left--
            } else left -= n
        }
    }

    private fun readFully(input: InputStream, want: Int): Int {
        var have = 0
        while (have < want) {
            val n = input.read(buffer, have, want - have)
            if (n < 0) break
            have += n
        }
        return have
    }

    private fun sleep(ms: Long) {
        val until = SystemClock.elapsedRealtime() + ms
        while (SystemClock.elapsedRealtime() < until) {
            if (stopped()) throw Stopped()
            Thread.sleep(200)
        }
    }

    /** Nothing has worked for a while: the job ends, and Android starts it again when there is a network. */
    class Retry(message: String) : Exception(message)

    private companion object {
        const val MAX_PART = 8 * 1024 * 1024
        const val GIVE_UP_AFTER = 3 * 60_000L
    }
}
