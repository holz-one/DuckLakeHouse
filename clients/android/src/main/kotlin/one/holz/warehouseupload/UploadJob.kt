package one.holz.warehouseupload

import android.app.Notification
import android.app.NotificationChannel
import android.app.NotificationManager
import android.app.PendingIntent
import android.app.job.JobInfo
import android.app.job.JobParameters
import android.app.job.JobScheduler
import android.app.job.JobService
import android.content.ClipData
import android.content.ComponentName
import android.content.Context
import android.content.Intent
import android.net.ConnectivityManager
import android.net.NetworkCapabilities
import android.net.Uri
import android.os.Build
import android.os.PersistableBundle
import android.util.Log
import java.util.concurrent.ConcurrentHashMap
import java.util.concurrent.TimeUnit
import java.util.concurrent.atomic.AtomicBoolean
import java.util.concurrent.locks.ReentrantLock
import kotlin.concurrent.thread

/**
 * Uploads what is waiting, in the background. Android runs it when there is a network, and starts it again when it
 * had to stop. A job for shared files also holds the permission to read them until they are uploaded.
 */
class UploadJob : JobService() {
    private val stops = ConcurrentHashMap<Int, AtomicBoolean>()

    override fun onStartJob(params: JobParameters): Boolean {
        val stop = AtomicBoolean(false)
        stops[params.jobId] = stop
        if (Build.VERSION.SDK_INT >= 34 && params.isUserInitiatedJob) {
            setNotification(params, NOTIFICATION_PROGRESS, progressNotification(this, "Starting uploads…", 0, 0),
                JOB_END_NOTIFICATION_POLICY_REMOVE)
        }
        thread(name = "upload-${params.jobId}") {
            val again = try {
                work(params, stop)
            } catch (e: Exception) {
                Log.e(TAG, "Uploads stopped", e)
                true
            }
            stops.remove(params.jobId)
            if (!stop.get()) jobFinished(params, again)
        }
        return true
    }

    override fun onStopJob(params: JobParameters): Boolean {
        stops[params.jobId]?.set(true)
        return true  // to go on later
    }

    /** True: start again later. */
    private fun work(params: JobParameters, stop: AtomicBoolean): Boolean {
        val batch = params.extras.getLong("batch", -1)
        // One file at a time, whichever job it comes from
        while (!lock.tryLock(1, TimeUnit.SECONDS)) {
            if (stop.get()) return true
        }
        try {
            val settings = Settings(this)
            val server = settings.server ?: return false
            val queue = Queue.get(this)
            val metered = (getSystemService(ConnectivityManager::class.java)).let { cm ->
                cm.getNetworkCapabilities((if (Build.VERSION.SDK_INT >= 28) params.network else null) ?: cm.activeNetwork)
                    ?.hasCapability(NetworkCapabilities.NET_CAPABILITY_NOT_METERED) != true
            }
            val withAuto = !(settings.wifiOnly && metered)
            val uploader = Uploader(this, Api(server, settings.apiKey)) { stop.get() }
            val manager = getSystemService(NotificationManager::class.java)
            var uploaded = 0
            var failed = 0
            while (!stop.get()) {
                val entry = queue.next(batch, withAuto) ?: break
                current = entry to uploader
                val left = queue.waiting(withAuto)
                manager.notify(NOTIFICATION_PROGRESS, progressNotification(this, entry.name +
                    if (left > 1) " and ${left - 1} more" else "", 0, 0))
                val ticker = thread(isDaemon = true) {
                    try {
                        while (true) {
                            Thread.sleep(2000)
                            manager.notify(NOTIFICATION_PROGRESS, progressNotification(this, entry.name +
                                if (left > 1) " and ${left - 1} more" else "", uploader.sent, uploader.size))
                        }
                    } catch (_: InterruptedException) {
                    }
                }
                try {
                    val (path, existed) = uploader.upload(entry)
                    queue.mark(entry.id, if (existed) Queue.SKIPPED else Queue.DONE, path)
                    if (!existed) uploaded++
                    releaseAccess(entry.uri)
                } catch (e: Failed) {
                    queue.mark(entry.id, Queue.FAILED, e.message)
                    failed++
                } catch (e: StopAll) {
                    queue.mark(entry.id, Queue.FAILED, e.message)
                    summary(this, e.message ?: "", true)
                    return false
                } catch (_: Stopped) {
                    return true
                } catch (e: Uploader.Retry) {
                    Log.i(TAG, "Trying again later: ${e.message}")
                    return true
                } finally {
                    ticker.interrupt()
                    current = null
                }
            }
            manager.cancel(NOTIFICATION_PROGRESS)
            if (uploaded + failed > 0) {
                summary(this, listOfNotNull(
                    if (uploaded > 0) "$uploaded uploaded" else null,
                    if (failed > 0) "$failed could not be uploaded" else null,
                ).joinToString(", "), failed > 0)
            }
            return stop.get()
        } finally {
            current = null
            lock.unlock()
        }
    }

    /** A file that was chosen in the app may be read until it is uploaded. */
    private fun releaseAccess(uri: Uri) {
        if (contentResolver.persistedUriPermissions.any { it.uri == uri }) {
            runCatching { contentResolver.releasePersistableUriPermission(uri, Intent.FLAG_GRANT_READ_URI_PERMISSION) }
        }
    }

    companion object {
        private const val TAG = "WarehouseUpload"
        private const val CHANNEL = "uploads"
        private const val NOTIFICATION_PROGRESS = 1
        private const val NOTIFICATION_SUMMARY = 2
        const val JOB_ALL = 1000
        const val JOB_AUTO = 1001

        private val lock = ReentrantLock(true)

        /** The file being uploaded, for the screen. */
        @Volatile var current: Pair<Entry, Uploader>? = null

        /**
         * Starts the uploads of a [batch], or of all that wait with -1. [files] are shared files that the job may read.
         * [visible]: the app is on the screen, so that Android 14 and newer let it run for as long as it needs.
         */
        fun schedule(context: Context, batch: Long, files: List<Uri> = emptyList(), visible: Boolean = false, wifiOnly: Boolean = false) {
            val id = when {
                batch >= 0 -> 10_000 + (batch % 1_000_000).toInt()
                wifiOnly -> JOB_AUTO
                else -> JOB_ALL
            }
            val scheduler = context.getSystemService(JobScheduler::class.java)
            if (batch < 0 && scheduler.getPendingJob(id) != null) return  // it would be stopped and started again
            val builder = JobInfo.Builder(id, ComponentName(context, UploadJob::class.java))
                .setRequiredNetworkType(if (wifiOnly) JobInfo.NETWORK_TYPE_UNMETERED else JobInfo.NETWORK_TYPE_ANY)
                .setExtras(PersistableBundle().apply { putLong("batch", batch) })
                .setBackoffCriteria(30_000, JobInfo.BACKOFF_POLICY_EXPONENTIAL)
            if (files.isNotEmpty()) {
                val clip = ClipData.newRawUri("", files[0])
                files.drop(1).forEach { clip.addItem(ClipData.Item(it)) }
                builder.setClipData(clip, Intent.FLAG_GRANT_READ_URI_PERMISSION)
            }
            if (visible && Build.VERSION.SDK_INT >= 34 && scheduler.canRunUserInitiatedJobs()) {
                builder.setUserInitiated(true)
            }
            try {
                scheduler.schedule(builder.build())
            } catch (e: RuntimeException) {
                Log.w(TAG, "Not as a user-initiated job: ${e.message}")
                if (Build.VERSION.SDK_INT >= 34) builder.setUserInitiated(false)
                scheduler.schedule(builder.build())
            }
        }

        fun cancelAll(context: Context) {
            val scheduler = context.getSystemService(JobScheduler::class.java)
            scheduler.allPendingJobs.filter { it.service.className == UploadJob::class.java.name }.forEach { scheduler.cancel(it.id) }
        }

        private fun channel(context: Context) {
            context.getSystemService(NotificationManager::class.java).createNotificationChannel(
                NotificationChannel(CHANNEL, "Uploads", NotificationManager.IMPORTANCE_LOW))
        }

        private fun openApp(context: Context) = PendingIntent.getActivity(context, 0,
            Intent(context, MainActivity::class.java).addFlags(Intent.FLAG_ACTIVITY_SINGLE_TOP), PendingIntent.FLAG_IMMUTABLE)

        fun progressNotification(context: Context, text: String, sent: Long, size: Long): Notification {
            channel(context)
            val percent = if (size > 0) (sent * 100 / size).toInt() else 0
            return Notification.Builder(context, CHANNEL)
                .setSmallIcon(R.drawable.ic_upload)
                .setContentTitle(if (size > 0) "Uploading, $percent%" else "Uploading")
                .setContentText(text)
                .setProgress(100, percent, size <= 0)
                .setOngoing(true)
                .setOnlyAlertOnce(true)
                .setContentIntent(openApp(context))
                .build()
        }

        private fun summary(context: Context, text: String, problem: Boolean) {
            channel(context)
            context.getSystemService(NotificationManager::class.java).notify(NOTIFICATION_SUMMARY,
                Notification.Builder(context, CHANNEL)
                    .setSmallIcon(R.drawable.ic_upload)
                    .setContentTitle(if (problem) "Some uploads did not work" else "Uploads finished")
                    .setContentText(text)
                    .setAutoCancel(true)
                    .setContentIntent(openApp(context))
                    .build())
        }
    }
}
