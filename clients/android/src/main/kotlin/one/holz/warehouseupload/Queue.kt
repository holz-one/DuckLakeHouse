package one.holz.warehouseupload

import android.content.ContentValues
import android.content.Context
import android.database.sqlite.SQLiteDatabase
import android.database.sqlite.SQLiteOpenHelper
import android.net.Uri

/** One file to upload. [batch] is what was shared or chosen together; [auto] marks new photos and videos. */
data class Entry(
    val id: Long, val batch: Long, val uri: Uri, val target: String, val name: String,
    val auto: Boolean, val state: String, val message: String?,
)

/** The files to upload and what became of them, kept across restarts. */
class Queue private constructor(context: Context) : SQLiteOpenHelper(context, "queue.db", null, 1) {

    override fun onCreate(db: SQLiteDatabase) {
        db.execSQL(
            """CREATE TABLE uploads (id INTEGER PRIMARY KEY AUTOINCREMENT, batch INTEGER NOT NULL, uri TEXT NOT NULL,
               target TEXT NOT NULL, name TEXT NOT NULL, auto INTEGER NOT NULL, state TEXT NOT NULL, message TEXT,
               changed INTEGER NOT NULL)"""
        )
        db.execSQL("CREATE INDEX uploads_state ON uploads (state, id)")
    }

    override fun onUpgrade(db: SQLiteDatabase, old: Int, new: Int) {}

    /** Adds files that are not waiting already. Returns how many. */
    fun add(batch: Long, files: List<Pair<Uri, String>>, auto: Boolean): Int {
        val db = writableDatabase
        var added = 0
        db.beginTransaction()
        try {
            for ((uri, target) in files) {
                val waiting = db.rawQuery("SELECT 1 FROM uploads WHERE state = ? AND uri = ? AND target = ?",
                    arrayOf(WAITING, uri.toString(), target)).use { it.moveToFirst() }
                if (waiting) continue
                db.insert("uploads", null, ContentValues().apply {
                    put("batch", batch); put("uri", uri.toString()); put("target", target)
                    put("name", target.substringAfterLast('/')); put("auto", if (auto) 1 else 0)
                    put("state", WAITING); put("changed", System.currentTimeMillis())
                })
                added++
            }
            db.setTransactionSuccessful()
        } finally {
            db.endTransaction()
        }
        return added
    }

    /** The next file to upload: of one batch, or of all with [batch] < 0. */
    fun next(batch: Long, withAuto: Boolean): Entry? = query(
        "state = ?" + (if (batch >= 0) " AND batch = $batch" else "") + (if (withAuto) "" else " AND auto = 0"),
        arrayOf(WAITING), "id", 1,
    ).firstOrNull()

    fun waiting(withAuto: Boolean = true): Int = readableDatabase.rawQuery(
        "SELECT count(*) FROM uploads WHERE state = ?" + if (withAuto) "" else " AND auto = 0", arrayOf(WAITING),
    ).use { it.moveToFirst(); it.getInt(0) }

    fun hasWaiting(batch: Long) = query("state = ? AND batch = $batch", arrayOf(WAITING), "id", 1).isNotEmpty()

    /** The newest files first, those still waiting before all others. */
    fun recent(limit: Int) = query(null, null, "state = '$WAITING' DESC, changed DESC, id DESC", limit)

    fun counts(): Map<String, Int> = readableDatabase.rawQuery("SELECT state, count(*) FROM uploads GROUP BY state", null)
        .use { c -> buildMap { while (c.moveToNext()) put(c.getString(0), c.getInt(1)) } }

    fun mark(id: Long, state: String, message: String? = null) {
        writableDatabase.update("uploads", ContentValues().apply {
            put("state", state); put("message", message); put("changed", System.currentTimeMillis())
        }, "id = ?", arrayOf(id.toString()))
        if (state != WAITING) prune()
    }

    fun retryFailed() = writableDatabase.execSQL("UPDATE uploads SET state = ?, message = NULL WHERE state = ?", arrayOf(WAITING, FAILED))

    fun clearFinished() = writableDatabase.delete("uploads", "state != ?", arrayOf(WAITING))

    fun clear() = writableDatabase.delete("uploads", null, null)

    /** Keeps only the newest finished files, so that the list stays short. */
    private fun prune() = writableDatabase.execSQL(
        "DELETE FROM uploads WHERE state != ? AND id NOT IN (SELECT id FROM uploads WHERE state != ? ORDER BY changed DESC LIMIT 500)",
        arrayOf(WAITING, WAITING),
    )

    private fun query(where: String?, args: Array<String>?, order: String, limit: Int): List<Entry> =
        readableDatabase.query("uploads", null, where, args, null, null, order, limit.toString()).use { c ->
            buildList {
                while (c.moveToNext()) add(Entry(
                    c.getLong(c.getColumnIndexOrThrow("id")), c.getLong(c.getColumnIndexOrThrow("batch")),
                    Uri.parse(c.getString(c.getColumnIndexOrThrow("uri"))), c.getString(c.getColumnIndexOrThrow("target")),
                    c.getString(c.getColumnIndexOrThrow("name")), c.getInt(c.getColumnIndexOrThrow("auto")) == 1,
                    c.getString(c.getColumnIndexOrThrow("state")), c.getString(c.getColumnIndexOrThrow("message")),
                ))
            }
        }

    companion object {
        const val WAITING = "waiting"
        const val DONE = "done"
        const val SKIPPED = "skipped"
        const val FAILED = "failed"

        @Volatile private var instance: Queue? = null
        fun get(context: Context) = instance ?: synchronized(this) {
            instance ?: Queue(context.applicationContext).also { instance = it }
        }
    }
}
