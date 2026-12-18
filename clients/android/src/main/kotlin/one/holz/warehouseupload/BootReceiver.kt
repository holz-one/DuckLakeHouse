package one.holz.warehouseupload

import android.content.BroadcastReceiver
import android.content.Context
import android.content.Intent

/** Jobs end when the phone is restarted or the app is updated: this starts them again. */
class BootReceiver : BroadcastReceiver() {
    override fun onReceive(context: Context, intent: Intent) {
        if (intent.action in setOf(Intent.ACTION_BOOT_COMPLETED, Intent.ACTION_MY_PACKAGE_REPLACED)) MediaJob.restore(context)
    }
}
