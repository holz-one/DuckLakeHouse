package one.holz.warehouseupload

import android.Manifest
import android.app.job.JobInfo
import android.app.job.JobParameters
import android.app.job.JobScheduler
import android.app.job.JobService
import android.content.ComponentName
import android.content.ContentUris
import android.content.Context
import android.content.pm.PackageManager
import android.net.Uri
import android.os.Build
import android.provider.MediaStore
import android.util.Log
import kotlin.concurrent.thread

/**
 * Puts new photos and videos in the queue. Android starts it when the media change, and a few times a day in case
 * that was missed. They go to the folder for photos, with the phone's folders kept, as default/personal/phone/DCIM/Camera.
 */
class MediaJob : JobService() {

    override fun onStartJob(params: JobParameters): Boolean {
        thread(name = "media") {
            try {
                val found = scan(this)
                if (found > 0) UploadJob.schedule(this, -1, wifiOnly = Settings(this).wifiOnly)
            } catch (e: Exception) {
                Log.e("WarehouseUpload", "Looking for new photos failed", e)
            }
            if (params.jobId == JOB_CHANGES) watch(this)  // a job for changes runs only once
            jobFinished(params, false)
        }
        return true
    }

    override fun onStopJob(params: JobParameters) = true

    companion object {
        private const val JOB_CHANGES = 2
        private const val JOB_DAILY = 3
        private val COLLECTIONS = mapOf(
            "images" to MediaStore.Images.Media.EXTERNAL_CONTENT_URI,
            "video" to MediaStore.Video.Media.EXTERNAL_CONTENT_URI,
        )

        fun permissions(): Array<String> = when {
            Build.VERSION.SDK_INT >= 33 -> arrayOf(Manifest.permission.READ_MEDIA_IMAGES, Manifest.permission.READ_MEDIA_VIDEO,
                Manifest.permission.ACCESS_MEDIA_LOCATION)
            Build.VERSION.SDK_INT >= 29 -> arrayOf(Manifest.permission.READ_EXTERNAL_STORAGE, Manifest.permission.ACCESS_MEDIA_LOCATION)
            else -> arrayOf(Manifest.permission.READ_EXTERNAL_STORAGE)
        }

        /** Whether photos may be read: all, or on Android 14 and newer those the user selected. */
        fun mayRead(context: Context): Boolean {
            fun has(p: String) = context.checkSelfPermission(p) == PackageManager.PERMISSION_GRANTED
            return when {
                Build.VERSION.SDK_INT >= 34 -> has(Manifest.permission.READ_MEDIA_IMAGES) || has(Manifest.permission.READ_MEDIA_VIDEO) ||
                    has(Manifest.permission.READ_MEDIA_VISUAL_USER_SELECTED)
                Build.VERSION.SDK_INT >= 33 -> has(Manifest.permission.READ_MEDIA_IMAGES) || has(Manifest.permission.READ_MEDIA_VIDEO)
                else -> has(Manifest.permission.READ_EXTERNAL_STORAGE)
            }
        }

        fun count(context: Context): Int = COLLECTIONS.values.sumOf { uri ->
            context.contentResolver.query(uri, arrayOf(MediaStore.MediaColumns._ID), null, null, null)?.use { it.count } ?: 0
        }

        /** Starts with what is on the phone now ([all]) or only with what comes after. */
        fun start(context: Context, all: Boolean) {
            val settings = Settings(context)
            for ((name, uri) in COLLECTIONS) {
                val newest = if (all) 0 else context.contentResolver.query(uri, arrayOf(MediaStore.MediaColumns._ID), null, null,
                    "${MediaStore.MediaColumns._ID} DESC")?.use { if (it.moveToFirst()) it.getLong(0) else 0 } ?: 0
                settings.setLastMedia(name, newest)
            }
            settings.autoBackup = true
            restore(context)
            context.getSystemService(JobScheduler::class.java).schedule(
                JobInfo.Builder(JOB_DAILY + 1, ComponentName(context, MediaJob::class.java)).setOverrideDeadline(0).build())
        }

        fun stop(context: Context) {
            Settings(context).autoBackup = false
            val scheduler = context.getSystemService(JobScheduler::class.java)
            scheduler.cancel(JOB_CHANGES)
            scheduler.cancel(JOB_DAILY)
            scheduler.cancel(UploadJob.JOB_AUTO)
        }

        /** After a restart of the phone, or when the app is opened: the jobs as the settings want them. */
        fun restore(context: Context) {
            val settings = Settings(context)
            if (!settings.connected) return
            if (settings.autoBackup && mayRead(context)) {
                watch(context)
                val scheduler = context.getSystemService(JobScheduler::class.java)
                if (scheduler.getPendingJob(JOB_DAILY) == null) {
                    scheduler.schedule(JobInfo.Builder(JOB_DAILY, ComponentName(context, MediaJob::class.java))
                        .setPeriodic(6 * 3600_000L).build())
                }
            }
            val queue = Queue.get(context)
            if (queue.waiting(withAuto = false) > 0) UploadJob.schedule(context, -1)
            if (queue.waiting() > queue.waiting(withAuto = false)) UploadJob.schedule(context, -1, wifiOnly = settings.wifiOnly)
        }

        private fun watch(context: Context) {
            if (!Settings(context).autoBackup) return
            val builder = JobInfo.Builder(JOB_CHANGES, ComponentName(context, MediaJob::class.java))
                .setTriggerContentUpdateDelay(10_000)
                .setTriggerContentMaxDelay(60_000)
            COLLECTIONS.values.forEach {
                builder.addTriggerContentUri(JobInfo.TriggerContentUri(it, JobInfo.TriggerContentUri.FLAG_NOTIFY_FOR_DESCENDANTS))
            }
            context.getSystemService(JobScheduler::class.java).schedule(builder.build())
        }

        /** Adds the photos and videos that came after the last look. Returns how many. One look at a time. */
        @Synchronized
        fun scan(context: Context): Int {
            val settings = Settings(context)
            if (!settings.autoBackup || !settings.connected || !mayRead(context)) return 0
            val base = settings.destination(settings.autoFolder)
            var added = 0
            for ((name, collection) in COLLECTIONS) {
                var last = settings.lastMedia(name)
                val folderColumn = if (Build.VERSION.SDK_INT >= 29) MediaStore.MediaColumns.RELATIVE_PATH else MediaStore.MediaColumns.DATA
                val found = mutableListOf<Pair<Uri, String>>()
                context.contentResolver.query(collection,
                    arrayOf(MediaStore.MediaColumns._ID, MediaStore.MediaColumns.DISPLAY_NAME, folderColumn),
                    "${MediaStore.MediaColumns._ID} > ?", arrayOf(last.toString()), "${MediaStore.MediaColumns._ID}")?.use { c ->
                    while (c.moveToNext()) {
                        val id = c.getLong(0)
                        val file = c.getString(1) ?: "$id"
                        var folder = c.getString(2) ?: ""
                        if (Build.VERSION.SDK_INT < 29) {  // the full path: the part inside the phone's storage
                            folder = folder.substringBeforeLast('/', "").replace(Regex("^/storage/[^/]+(/0)?/?"), "")
                        }
                        found += ContentUris.withAppendedId(collection, id) to
                            listOf(base, Files.safeFolder(folder), Files.safeName(file)).filter { it.isNotEmpty() }.joinToString("/")
                        last = id
                    }
                }
                if (found.isNotEmpty()) {
                    added += Queue.get(context).add(System.currentTimeMillis(), found, auto = true)
                    settings.setLastMedia(name, last)
                }
            }
            return added
        }
    }
}
