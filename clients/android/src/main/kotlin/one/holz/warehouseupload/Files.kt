package one.holz.warehouseupload

import android.Manifest
import android.content.ContentResolver
import android.content.Context
import android.content.pm.PackageManager
import android.net.Uri
import android.os.Build
import android.provider.DocumentsContract
import android.provider.MediaStore
import android.provider.OpenableColumns
import java.io.InputStream

/** A file on the phone as it is uploaded: its size, and when it was changed (Unix seconds) if that is known. */
data class Described(val size: Long, val modified: Double?)

object Files {

    /** The name a shared or chosen file is given in the Warehouse. */
    fun displayName(context: Context, uri: Uri): String {
        val name = runCatching {
            context.contentResolver.query(uri, arrayOf(OpenableColumns.DISPLAY_NAME), null, null, null)?.use {
                if (it.moveToFirst()) it.getString(0) else null
            }
        }.getOrNull() ?: uri.lastPathSegment ?: "file"
        return safeName(name)
    }

    /** One part of a path, as the server takes it: no slashes, control characters or hidden names, at most 240 bytes. */
    fun safeName(name: String): String {
        var n = name.replace(Regex("[/\\\\\\p{Cntrl}]"), "_").trim()
        if (n.startsWith(".")) n = "_$n"
        if (n.isEmpty()) n = "file"
        while (n.toByteArray().size > 240) {
            val dot = n.lastIndexOf('.').takeIf { it > 0 && n.length - it <= 12 } ?: n.length
            n = n.substring(0, dot - 1) + n.substring(dot)
        }
        return n
    }

    /** A folder as the user typed it, in the form default/photos. */
    fun safeFolder(folder: String) = folder.split('/').map { it.trim() }.filter { it.isNotEmpty() }.joinToString("/") { safeName(it) }

    fun describe(context: Context, uri: Uri): Described {
        var size: Long? = null
        var modified: Double? = null
        context.contentResolver.query(uri, null, null, null, null)?.use { c ->
            if (c.moveToFirst()) {
                fun long(column: String) = c.getColumnIndex(column).takeIf { it >= 0 && !c.isNull(it) }?.let { c.getLong(it) }
                size = long(OpenableColumns.SIZE)
                modified = long(DocumentsContract.Document.COLUMN_LAST_MODIFIED)?.let { it / 1000.0 }
                    ?: long(MediaStore.MediaColumns.DATE_MODIFIED)?.toDouble()
            }
        }
        if (size == null || size!! < 0) {
            size = context.contentResolver.openFileDescriptor(uri, "r")?.use { it.statSize }
        }
        if (size == null || size!! < 0) throw Failed("The size of this file is not known, so it can't be uploaded", 400)
        return Described(size!!, modified?.takeIf { it > 0 })
    }

    /** Opens a file. Photos keep their location, which Android otherwise removes, when the app may read it. */
    fun open(context: Context, uri: Uri): InputStream {
        var u = uri
        if (uri.scheme == ContentResolver.SCHEME_CONTENT && uri.authority == MediaStore.AUTHORITY &&
            Build.VERSION.SDK_INT >= 29 &&
            context.checkSelfPermission(Manifest.permission.ACCESS_MEDIA_LOCATION) == PackageManager.PERMISSION_GRANTED) {
            u = MediaStore.setRequireOriginal(uri)
        }
        return context.contentResolver.openInputStream(u) ?: throw Failed("The file can't be opened", 400)
    }
}
